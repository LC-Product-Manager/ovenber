# -*- coding: utf-8 -*-
"""感知端 · 音频管线 v2：待机唤醒 + PTT 按键 + TTS 播放 + 打断。

模式（2026-12-07 桌宠常驻需求）：
    standby（默认待机）：仅 KWS 唤醒词监听（低耗），说「小弟」唤醒；
                        F9 仍可用（按键直接唤醒）
    awake（活跃）：KWS 停（省 CPU），VAD 自动收音（说完自动停，不按 F9），
                  F9 按住说话照旧；TTS 播放期间收音静默（防自听回环）；
                  90 秒无语音交互自动回 standby

音频事件仍走协议：speech_event（语音段）/ interrupt；新增 wake_event（唤醒通知大脑应答）。
模型：models/kws/wenetspeech + models/kws/keywords.txt（sherpa-onnx KWS，int8 约 5MB）。
"""
from __future__ import annotations

import base64
import io
import threading
import time
import wave as _w

from src.common import protocol
from src.common.paths import MODELS_DIR

VK = {"f9": 0x78, "ctrl": 0xA2, "esc": 0x1B}
SR = 16000
MIN_DUR_SEC = 0.3       # 过短视为误触
AWAKE_TIMEOUT = 90      # 活跃无交互回落秒数
VAD_THRES_RMS = 700.0   # 人声 RMS 门槛（16bit PCM）
VAD_SIL_SEC = 0.4       # 静音收尾秒数（2026-12-10 延迟优化 0.8→0.4：省 0.4s 固定等待；
                        # 代价是语速慢时偶发尾音被切，靠 ASR 上下文+20条历史兜语义）
VAD_MAX_SEC = 30.0      # 单段最长


def _alog(msg: str) -> None:
    """音频链路事件落盘（data/run/sensor-audio.log）——排查无声/唤醒问题的关键观测点。"""
    try:
        from src.common.paths import DATA_DIR

        d = DATA_DIR / "run"
        d.mkdir(parents=True, exist_ok=True)
        with open(str(d / "sensor-audio.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _key_down(vk: int) -> bool:
    import ctypes

    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


def _load_kws():
    """懒加载 KWS 唤醒词引擎。失败返回 None（F9 模式照常可用）。"""
    try:
        import sherpa_onnx

        m = MODELS_DIR / "kws" / "wenetspeech"
        kw = MODELS_DIR / "kws" / "keywords.txt"
        enc = m / "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"
        dec = m / "decoder-epoch-12-avg-2-chunk-16-left-64.onnx"
        joi = m / "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"
        tok = m / "tokens.txt"
        if not (enc.exists() and dec.exists() and joi.exists() and tok.exists() and kw.exists()):
            _alog("KWS 模型缺失（models/kws/），待机唤醒不可用，仅 F9 模式")
            return None
        return sherpa_onnx.KeywordSpotter(
            encoder=str(enc), decoder=str(dec), joiner=str(joi),
            tokens=str(tok), keywords_file=str(kw),
            num_threads=1, keywords_threshold=0.25,
        )
    except Exception as e:
        _alog(f"KWS 加载失败: {type(e).__name__}: {e}")
        return None


class AudioPipeline:
    def __init__(self, app, ptt_key: str = "f9", wake_enabled: bool = True):
        self.app = app
        self.vk = VK.get((ptt_key or "f9").lower(), VK["f9"])
        self.wake_enabled = bool(wake_enabled)
        self._stop = threading.Event()
        self._status = "init"      # init | ready | standby | awake | no_mic | error
        self._rec_buf: list[bytes] = []
        self._rec_frames = 0
        self._rec_stream = None
        # 播放
        self._play_q: list[dict] = []
        self._play_cv = threading.Condition()
        self._cur_stream = None
        self._abort_play = False
        self._pause_play = False   # 2026-12-10 T4b：音乐真暂停（进度保留；仅作用于音乐段）
        # 唤醒状态机
        self._mode = "standby" if self.wake_enabled else "awake"
        self._wake_expire = time.time() + AWAKE_TIMEOUT
        self._kws = None
        self._kws_in = None        # 待机 KWS 常驻采集流
        self._kws_stream = None
        self._kws_thread = None
        self._kws_chunks: list[bytes] = []   # KWS 音频块缓冲
        self._kws_lock = threading.Lock()
        self._barge_stream = None    # 2026-12-10 P0：awake 播放期间的独立唤醒词流（barge-in）
        self._vad_in = None        # 活跃自动收音流
        self._vad_thread = None
        self._ptt_active = False   # F9 录音中（期间 VAD/KWS 挂起）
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

    @property
    def is_standby(self) -> bool:
        return self._mode == "standby"

    # ---------- 生命周期 ----------

    def start(self) -> None:
        threading.Thread(target=self._key_loop, name="ptt-keys", daemon=True).start()
        threading.Thread(target=self._play_loop, name="tts-play", daemon=True).start()
        threading.Thread(target=self._mode_watcher, name="mode-watcher", daemon=True).start()
        if self._sd:
            self._status = "ready"
            if self.wake_enabled:
                self._enter_standby()

    def stop(self) -> None:
        self._stop.set()
        self.stop_playback()
        for s in (self._kws_in, self._vad_in):
            if s is not None:
                try:
                    s.stop()
                    s.close()
                except Exception:
                    pass

    # ---------- 模式切换 ----------

    def _enter_standby(self) -> None:
        """待机：开 KWS 常驻采集（低 CPU：100ms 一块、单线程 int8 推理）。"""
        with self._kws_lock:
            if self._kws_in is not None or not self._sd or not self.wake_enabled:
                return
            if self._kws is None:
                self._kws = _load_kws()
                if self._kws is None:
                    return
            import sounddevice as sd

            try:
                self._kws_stream = self._kws.create_stream()
                self._kws_in = sd.InputStream(
                    samplerate=SR, channels=1, dtype="int16", blocksize=1600, callback=self._kws_cb)
                self._kws_in.start()
                if self._kws_thread is None or not self._kws_thread.is_alive():
                    self._kws_thread = threading.Thread(target=self._kws_loop, name="kws", daemon=True)
                    self._kws_thread.start()
            except Exception as e:
                _alog(f"KWS 采集流打开失败: {e}，回 F9 模式")
                self._kws_in = None
                return
            self._mode = "standby"
            self._status = "standby"
        _alog("进入待机（KWS 监听中：小弟）")

    def _enter_awake(self, by: str) -> None:
        """唤醒：关 KWS，开 VAD 自动收音。by: kws|f9|brain。"""
        with self._kws_lock:
            if self._mode == "awake":
                self._wake_expire = time.time() + AWAKE_TIMEOUT
                return
            k = self._kws_in
            self._kws_in = None
            self._kws_stream = None
            if k is not None:
                try:
                    k.stop()
                    k.close()
                except Exception:
                    pass
            self._mode = "awake"
            self._status = "awake"
        self._wake_expire = time.time() + AWAKE_TIMEOUT
        if by == "kws":
            _alog("唤醒词命中 → 活跃（应答一声）")
            # 本地应答一声（不等大脑，立即反馈）
            self._local_ack()
            self.app.send_event(protocol.WAKE_EVENT, {"keyword": "小弟"})
        elif by == "barge":
            # 2026-12-10 P0：打断场景不 ack——媒体静默本身就是“我听到了”的反馈，
            # 再插一句“我在”会盖掉你打断后紧跟着说的话
            _alog("唤醒词打断播放 → 活跃收音（不 ack，等你说话）")
        else:
            _alog(f"按键/大脑唤醒（{by}）→ 活跃")
        self._vad_start()

    def _local_ack(self) -> None:
        """唤醒即答：一句话 WAV 内嵌（离线，18KB 级）——免 TTS 延迟。"""
        try:
            from src.sensor.voice_assets import ACK_WAV_B64

            data = base64.b64decode(ACK_WAV_B64)
            self.on_tts_play({"seq": -1, "fmt": "wav", "audio_b64": ACK_WAV_B64.decode("ascii"),
                              "text": "我在"})
        except Exception:
            pass  # 资产缺失就静默，等大脑回话

    def _vad_start(self) -> None:
        if not self._sd or self._vad_in is not None:
            return
        import sounddevice as sd

        try:
            self._vad_in = sd.InputStream(
                samplerate=SR, channels=1, dtype="int16", blocksize=1600, callback=self._vad_cb)
            self._vad_in.start()
            if self._vad_thread is None or not self._vad_thread.is_alive():
                self._vad_thread = threading.Thread(target=self._vad_loop, name="vad", daemon=True)
                self._vad_thread.start()
        except Exception as e:
            _alog(f"VAD 采集流打开失败: {e}")

    def _vad_stop(self) -> None:
        v = self._vad_in
        self._vad_in = None
        if v is not None:
            try:
                v.stop()
                v.close()
            except Exception:
                pass

    def _mode_watcher(self) -> None:
        """活跃超时回落待机（无语音、无播报、无按键时）。"""
        while not self._stop.is_set():
            time.sleep(2.0)
            try:
                if (self._mode == "awake" and time.time() > self._wake_expire
                        and self._cur_stream is None and not self._ptt_active):
                    _alog("活跃超时（90s 无交互）→ 待机")
                    self._vad_stop()
                    if self.wake_enabled:
                        self._enter_standby()
            except Exception as e:
                _alog(f"模式看护异常: {e}")

    # ---------- KWS 待机监听 ----------

    def _kws_cb(self, indata, frames, t, status):
        # 2026-12-10 P0 协议：播放期间不再丢帧——媒体让路的前提是“喊小弟能被听见”
        if self._kws_in is None or self._ptt_active:
            return
        with self._kws_lock:
            self._kws_chunks.append(bytes(indata))
            if len(self._kws_chunks) > 80:
                del self._kws_chunks[:40]

    def _kws_loop(self) -> None:
        """待机 KWS 推理循环：拿缓冲块喂 stream，命中即唤醒。"""
        import numpy as np

        while not self._stop.is_set():
            time.sleep(0.06)
            with self._kws_lock:
                if self._kws_stream is None:
                    continue
                chunks = self._kws_chunks
                self._kws_chunks = []
            if not chunks:
                continue
            try:
                for ch in chunks:
                    arr = np.frombuffer(ch, dtype=np.int16).astype(np.float32) / 32768.0
                    self._kws_stream.accept_waveform(SR, arr)
                while self._kws is not None and self._kws.is_ready(self._kws_stream):
                    self._kws.decode_stream(self._kws_stream)
                    kw = self._kws.get_result(self._kws_stream)
                    if kw and "小桌" in kw:
                        self._kws.reset_stream(self._kws_stream)
                        if self._cur_stream is not None or self._play_q:
                            # 2026-12-10 P0：播放中唤醒 = barge-in，秒停媒体+掐回合，转收音
                            self.on_barge_in("standby")
                            self._enter_awake("barge")
                        else:
                            self._enter_awake("kws")
                        return   # 本线程退役；再入待机时重建
            except Exception as e:
                _alog(f"KWS 推理异常: {e}")
                time.sleep(1)

    # ---------- VAD 自动收音（活跃期，无需按键） ----------

    def _vad_cb(self, indata, frames, t, status):
        # 音频回调仅占位（read 轮询模式采集）；播放/按键期间由 _vad_loop 跳过
        return

    def _vad_loop(self) -> None:
        """轮询拉流 VAD：RMS 起音 → 收集 → 静音 0.8s / 超 30s 切段 → speech_event。
        2026-12-10 P0：播放期间不再整体丢帧——照常 read（防缓冲溢出）喂 barge KWS，
        仅跳过 VAD 人声阈值判定（音乐能量会让 VAD 乱触发，唤醒词是词级匹配不受影响）。"""
        import numpy as np

        rec: list = []
        sil = 0.0
        t0 = 0.0
        while not self._stop.is_set() and self._vad_in is not None:
            time.sleep(0.1)
            if self._ptt_active or self._vad_in is None:
                continue
            try:
                data, _ = self._vad_in.read(1600)   # 100ms 一块（播放期间也要读）
            except Exception:
                break
            if self._cur_stream is not None or self._play_q:
                # 播放期间：VAD 静默（防自听回环），改喂唤醒词检测
                self._barge_detect(data)
                continue
            arr = np.frombuffer(data, dtype=np.int16)
            rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2)))
            if rms > VAD_THRES_RMS:
                if not rec:
                    t0 = time.time()
                rec.append(arr.copy())
                sil = 0.0
            elif rec:
                sil += 0.1
                rec.append(arr.copy())          # 尾部静音带上，识别更稳
                if sil >= VAD_SIL_SEC or time.time() - t0 >= VAD_MAX_SEC:
                    self._vad_flush(rec, t0)
                    rec = []
                    sil = 0.0

    def _vad_flush(self, rec, t0: float) -> None:
        import numpy as np

        if not rec:
            return
        raw = np.concatenate(rec).astype(np.int16).tobytes()
        dur = time.time() - t0
        frames = len(raw) // 2
        if dur < MIN_DUR_SEC or frames < SR * MIN_DUR_SEC:
            return
        bio = io.BytesIO()
        with _w.open(bio, "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(SR)
            f.writeframes(raw)
        wav = bio.getvalue()
        self._wake_expire = time.time() + AWAKE_TIMEOUT   # 有语音交互：活跃期续期
        _alog(f"VAD 自动切段 {dur:.1f}s → 发大脑")
        self.app.send_event(
            protocol.SPEECH_EVENT,
            {
                "audio_b64": base64.b64encode(wav).decode("ascii"),
                "duration_ms": int(dur * 1000),
                "sample_rate": SR,
            },
        )

    # ---------- F9 按键（保留：手动唤醒/手动录音） ----------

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
            if _key_down(VK["esc"]):
                if self._abort_play is False and (self._cur_stream is not None):
                    self.app.send_event(protocol.INTERRUPT, {"origin": "esc"})
                self.stop_playback()
            prev = now
            time.sleep(0.02)

    def _on_press(self) -> None:
        self._ptt_active = True
        if self._cur_stream is not None:  # 播报中抢话
            self.app.send_event(protocol.INTERRUPT, {"origin": "ptt"})
            self.stop_playback()
        if self._rec_stream is not None:
            return
        if self._mode != "awake":
            self._enter_awake("f9")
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
        self._ptt_active = False
        st, self._rec_stream = self._rec_stream, None
        dur = time.time() - getattr(self, "_rec_t0", time.time())
        try:
            if st is not None:
                st.stop()
                st.close()
        except Exception:
            pass
        self._status = "awake" if self._mode == "awake" else "ready"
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
        self._wake_expire = time.time() + AWAKE_TIMEOUT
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
        _alog(f"入队 TTS 段：seq={data.get('seq')} 长度={len(data.get('audio_b64') or '')}b 文本={(data.get('text') or '')[:30]}")
        self._wake_expire = time.time() + AWAKE_TIMEOUT   # 播报也是交互（活跃期续期）
        with self._play_cv:
            self._play_q.append(data)
            self._play_cv.notify_all()

    def stop_playback(self) -> None:
        _alog("停止播报（stop_playback 被调）")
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

    # ---------- barge-in：对话优先协议（2026-12-10 P0）----------

    def pause_playback(self) -> None:
        """暂停音乐段（T4b 主动汇报让路）：进度保留，恢复后从原处继续。
        只作用于音乐段——TTS 汇报段照常播，否则汇报自己卡死自己。幂等：已暂停不重复动作。"""
        if self._pause_play:
            return
        _alog("暂停音乐（主动汇报让路，进度保留）")
        self._pause_play = True

    def resume_playback(self) -> None:
        if not self._pause_play:
            return
        _alog("恢复音乐播放")
        self._pause_play = False

    @staticmethod
    def _is_music_seg(seg: dict) -> bool:
        return seg.get("seq") == 900 or seg.get("src") in ("music", "netease")

    def on_barge_in(self, origin: str) -> None:
        """播放期间唤醒词命中 → 对话优先：秒停媒体、掐活跃回合、转收音。
        INTERRUPT 幂等：无活跃回合时大脑侧空转无害；WAKE_EVENT(barge) 让大脑
        标记媒体暂停态（答完问是否继续放的依据）。"""
        _alog(f"barge-in（{origin}）：停播+INTERRUPT+转收音")
        self.stop_playback()
        self.app.send_event(protocol.INTERRUPT, {"origin": f"barge-{origin}"})
        self.app.send_event(protocol.WAKE_EVENT, {"keyword": "小弟", "barge": True})

    def _ensure_barge_kws(self):
        """awake 播放期间的唤醒词检测流（懒加载，与 standby 的 _kws_stream 互斥使用：
        standby 时 _vad_in=None 本方法不会被调；awake 时 _kws_stream=None，无并发碰 self._kws）"""
        if self._barge_stream is not None:
            return self._barge_stream
        with self._kws_lock:
            if self._kws is None:
                self._kws = _load_kws()
            if self._kws is None:
                return None
            if self._barge_stream is None:
                try:
                    self._barge_stream = self._kws.create_stream()
                except Exception as e:
                    _alog(f"barge KWS stream 创建失败: {e}")
        return self._barge_stream

    def _barge_detect(self, raw: bytes) -> None:
        """播放期间喂唤醒词流：命中即 barge（词级匹配不受音乐能量干扰，
        故无需 AEC——这是“对话优先、媒体让路”协议成立的前提）"""
        stream = self._ensure_barge_kws()
        if stream is None:
            return
        import numpy as np

        try:
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            stream.accept_waveform(SR, arr)
            while self._kws is not None and self._kws.is_ready(stream):
                self._kws.decode_stream(stream)
                kw = self._kws.get_result(stream)
                if kw and "小桌" in kw:
                    self._kws.reset_stream(stream)
                    self.on_barge_in("awake")
                    return
        except Exception as e:
            _alog(f"barge 检测异常: {type(e).__name__}: {e}")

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
            _alog(f"!! 无音频设备（miniaudio={self._ma} sounddevice={self._sd}），文本被丢弃：{(seg.get('text') or '')[:30]}")
            print(f"[音频] 播报(无音频设备) {seg.get('text','')[:40]}")
            return
        import miniaudio
        import sounddevice as sd

        music_seg = self._is_music_seg(seg)   # 暂停只作用于音乐段（T4b）

        # WAV ack 走解码同一条路（miniaudio 也认 wav）
        try:
            raw = base64.b64decode(seg.get("audio_b64", ""))
            sf = miniaudio.decode(raw)  # mp3/wav → PCM(int16 array)
        except Exception as e:
            _alog(f"!! 解码失败(1): {type(e).__name__}: {e}")
            print(f"[音频] 解码失败: {e}")
            return
        try:
            import numpy as _np

            nch = sf.nchannels                       # miniaudio 属性：nchannels（无下划线）
            frames = _np.frombuffer(bytes(sf.samples), dtype=_np.int16).reshape(-1, nch)
        except Exception as e:
            _alog(f"!! 解码失败(2): {type(e).__name__}: {e}")
            print(f"[音频] 解码失败: {e}")
            return
        try:
            self._cur_stream = sd.OutputStream(samplerate=sf.sample_rate, channels=nch, dtype="int16")
            self._cur_stream.start()
            _alog(f"开始播放：{frames.shape[0]/sf.sample_rate:.1f}s {sf.sample_rate}Hz {nch}ch 文本={(seg.get('text') or '')[:30]}")
            block = 800   # 33ms/块：正好喂 30Hz 电平上报（波纹可视化粒度）
            total = frames.shape[0]
            # —— 实时电平：RMS → 增益+限幅 → attack/release 平滑 → 30Hz 上报 ——
            # （2026-12-08 桌宠光环"随声音高低扩散聚拢"的数据源，真实播放流而非预演包络）
            lv = 0.0
            t_last = time.time()
            i = 0
            while i < total:
                if self._abort_play:
                    _alog("播放被中断(abort)")
                    break
                if self._pause_play and music_seg:
                    time.sleep(0.1)          # 音乐暂停中：不写帧不上报电平，进度原地保留
                    continue
                j = min(i + block, total)
                chunk = frames[i:j]
                self._cur_stream.write(chunk)
                try:
                    m = chunk.astype(_np.int32)
                    if nch > 1:
                        m = m.mean(axis=1)
                    rms = float(_np.sqrt((m.astype(_np.float64) ** 2).mean())) if m.size else 0.0
                except Exception:
                    rms = 0.0
                raw = min(1.0, (rms / 32768.0) * 6.0)   # 增益×6 补语音能量，硬限幅封顶 1
                k = 0.55 if raw > lv else 0.10          # attack≈40ms 快扩散 / release≈250ms 缓聚拢
                lv += (raw - lv) * k
                now = time.time()
                if now - t_last >= 0.033:               # ~30Hz 节流
                    t_last = now
                    try:
                        self.app.send_event(protocol.AUDIO_LEVEL, {"v": round(lv, 3)})
                    except Exception:
                        pass
                i = j
            else:
                _alog("播放完整结束")
        except Exception as e:
            _alog(f"!! 播放失败: {type(e).__name__}: {e}")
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
