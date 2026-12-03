"""感知端 · 音频管线：PTT 按键采集 + TTS 播放 + 打断。

交互（本阶段，无唤醒词）：
    按住 F9  → 录音（再按一次无效，松开结束）
    松开 F9  → 语音段发大脑（speech_event）
    Esc      → 停止当前播报 + 通知大脑打断
    TTS 期间按 F9 → 停播并直接开始新录音（抢话）

设备映射在 config：sensor.ptt_key = f9 | ctrl
"""
from __future__ import annotations

import base64
import ctypes
import io
import threading
import time
import wave as _w

from src.common import protocol

VK = {"f9": 0x78, "ctrl": 0xA2, "esc": 0x1B}
SR = 16000
MIN_DUR_SEC = 0.3  # 过短视为误触


def _key_down(vk: int) -> bool:
    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


class AudioPipeline:
    def __init__(self, app, ptt_key: str = "f9"):
        self.app = app
        self.vk = VK.get((ptt_key or "f9").lower(), VK["f9"])
        self._stop = threading.Event()
        self._status = "init"      # init | ready | listening | no_mic | error
        self._rec_buf: list[bytes] = []
        self._rec_frames = 0
        self._rec_stream = None
        # 播放
        self._play_q: list[dict] = []
        self._play_cv = threading.Condition()
        self._cur_stream = None
        self._abort_play = False
        # 依赖探测
        try:
            import sounddevice  # noqa: F401

            self._sd = True
        except Exception:
            self._sd = False
            self._status = "no_mic"
        try:
            import miniaudio  # noqa: F401

            self._ma = True
        except Exception:
            self._ma = False

    @property
    def status(self) -> str:
        return self._status

    # ---------- 生命周期 ----------

    def start(self) -> None:
        threading.Thread(target=self._key_loop, name="ptt-keys", daemon=True).start()
        threading.Thread(target=self._play_loop, name="tts-play", daemon=True).start()
        if self._sd:
            self._status = "ready"

    def stop(self) -> None:
        self._stop.set()
        self.stop_playback()

    # ---------- 录音（PTT） ----------

    def _key_loop(self) -> None:
        if not self._sd:
            return
        prev = False
        while not self._stop.is_set():
            now = _key_down(self.vk)
            try:
                if now and not prev:
                    self._on_press()
                elif not now and prev:
                    self._on_release()
            except Exception as e:
                print(f"[音频] 采集异常: {e}")
                self._status = "error"
            # Esc 全局：停播 + 打断
            if _key_down(VK["esc"]):
                if self._abort_play is False and (self._cur_stream is not None):
                    self.app.send_event(protocol.INTERRUPT, {"origin": "esc"})
                self.stop_playback()
            prev = now
            time.sleep(0.02)

    def _on_press(self) -> None:
        if self._cur_stream is not None:  # 播报中抢话
            self.app.send_event(protocol.INTERRUPT, {"origin": "ptt"})
            self.stop_playback()
        if self._rec_stream is not None:
            return
        import sounddevice as sd

        self._rec_buf, self._rec_frames = [], 0
        self._rec_t0 = time.time()

        def cb(indata, frames, t, status):
            self._rec_buf.append(indata.tobytes())
            self._rec_frames += frames

        try:
            self._rec_stream = sd.InputStream(
                samplerate=SR, channels=1, dtype="int16", callback=cb
            )
            self._rec_stream.start()
            self._status = "listening"
            print("[音频] ● 录音中（松开结束）")
        except Exception as e:
            self._rec_stream = None
            self._status = "no_mic"
            print(f"[音频] 麦克风打开失败: {e}")

    def _on_release(self) -> None:
        st, self._rec_stream = self._rec_stream, None
        dur = time.time() - getattr(self, "_rec_t0", time.time())
        try:
            if st is not None:
                st.stop()
                st.close()
        except Exception:
            pass
        self._status = "ready"
        if dur < MIN_DUR_SEC or self._rec_frames < SR * MIN_DUR_SEC:
            print("[音频] 按住时间太短，忽略")
            return
        raw = b"".join(self._rec_buf)
        bio = io.BytesIO()
        with _w.open(bio, "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(SR)
            f.writeframes(raw)
        wav = bio.getvalue()
        self.app.send_event(
            protocol.SPEECH_EVENT,
            {
                "audio_b64": base64.b64encode(wav).decode("ascii"),
                "duration_ms": int(dur * 1000),
                "sample_rate": SR,
            },
        )
        print(f"[音频] 已发送语音段 {dur:.1f}s → 大脑识别中…")

    # ---------- 播放 ----------

    def on_tts_play(self, data: dict) -> None:
        with self._play_cv:
            self._play_q.append(data)
            self._play_cv.notify_all()

    def stop_playback(self) -> None:
        with self._play_cv:
            self._abort_play = True
            self._play_q.clear()
            self._play_cv.notify_all()
        st = self._cur_stream
        if st is not None:
            try:
                st.abort()
            except Exception:
                pass

    def _play_loop(self) -> None:
        while not self._stop.is_set():
            with self._play_cv:
                while not self._play_q and not self._stop.is_set():
                    self._play_cv.wait(0.3)
                if self._stop.is_set():
                    break
                if self._abort_play:
                    self._play_q.clear()
                    self._abort_play = False
                    continue
                seg = self._play_q.pop(0)
            self._play_one(seg)

    def _play_one(self, seg: dict) -> None:
        if not self._ma or not self._sd:
            print(f"[音频] 播报(无音频设备) {seg.get('text','')[:40]}")
            return
        import miniaudio
        import sounddevice as sd

        try:
            raw = base64.b64decode(seg.get("audio_b64", ""))
            sf = miniaudio.decode(raw)  # mp3 → PCM(int16 array)
        except Exception as e:
            print(f"[音频] 解码失败: {e}")
            return
        try:
            import numpy as _np

            nch = sf.nchannels                       # miniaudio 属性：nchannels（无下划线）
            frames = _np.frombuffer(bytes(sf.samples), dtype=_np.int16).reshape(-1, nch)
        except Exception as e:
            print(f"[音频] 解码失败: {e}")
            return
        try:
            self._cur_stream = sd.OutputStream(samplerate=sf.sample_rate, channels=nch, dtype="int16")
            self._cur_stream.start()
            # 150ms 一块写入（write 需 2D 帧数组：逐块切片），响应打断
            block = 2400  # frames/block
            total = frames.shape[0]
            i = 0
            while i < total:
                if self._abort_play:
                    break
                j = min(i + block, total)
                self._cur_stream.write(frames[i:j])
                i = j
        except Exception as e:
            print(f"[音频] 播放失败: {e}")
            import traceback

            traceback.print_exc()
        finally:
            st, self._cur_stream = self._cur_stream, None
            try:
                if st is not None:
                    st.stop()
                    st.close()
            except Exception:
                pass
            with self._play_cv:
                self._abort_play = False if self._play_q == [] and self._cur_stream is None else self._abort_play
