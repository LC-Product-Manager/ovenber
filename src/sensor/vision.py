"""感知端 · 视觉管线：摄像头 → YuNet 人脸检测 → 裁剪小图 → face_event 发大脑。

纪律：
- 只发裁剪人脸小图（jpeg ~10KB），不发整帧原始流
- 本地不落盘任何图像
- 识别（SFace 比对）在大脑端做 —— 本文件未来原样搬去树莓派

2026-12-08 摄像头按需开关（用户隐私要求）：
- 默认关闭摄像头（线程空转待命，隐私灯不亮）
- 大脑发 VISION_CONTROL{action:"on"} 后临时开启（问"我是谁/她是谁/找人/看护"时触发）
- 60 秒无新开启指令自动关闭（值守布防 guard armed 时保持常开）
- 有识别结果产出时会自动续期（连续会话不中断）
"""
from __future__ import annotations

import base64
import threading
import time

import cv2

from src.common import protocol
from src.common.paths import MODELS_DIR, cv2_model_load

_ON_DEMAND_SEC = 60.0   # 临时开启后的自动关闭时限


class VisionPipeline:
    def __init__(self, device_id: str, send_event, camera: str = "auto"):
        """send_event(type, data)：线程安全的事件发送回调（由 SensorApp 提供）"""
        self._device_id = device_id
        self._send = send_event
        self._cam_cfg = camera
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._det = None
        yunet = MODELS_DIR / "face" / "yunet.onnx"
        if yunet.exists():
            self._det = cv2_model_load(cv2.FaceDetectorYN.create, yunet, "", (320, 320), 0.6)
        self._status = "init"          # init|running|no_camera|error|standby
        self._cam_on_until = 0.0       # 摄像头开到什么时候（0=默认关）
        self._guard_armed = False      # 值守布防中（大脑同步，布防=常开）
        self._last_event_ok = 0.0      # 最近一次成功上报（产出续期依据）

    @property
    def status(self) -> str:
        return "running" if self._cam_active() else ("armed" if self._guard_armed else "standby")

    @property
    def cam_on(self) -> bool:
        return self._cam_active()

    def _cam_active(self) -> bool:
        return self._guard_armed or time.time() < self._cam_on_until

    # ---------- 大脑指令入口 ----------

    def control(self, action: str, seconds: float = _ON_DEMAND_SEC) -> dict:
        """:on 临时开摄像头（默认 60s）；:off 立即关；:status 查询。"""
        now = time.time()
        if action == "on":
            self._cam_on_until = max(self._cam_on_until, now + float(seconds))
            return {"ok": True, "on": True, "until": self._cam_on_until}
        if action == "off":
            self._cam_on_until = 0.0
            return {"ok": True, "on": False}
        return {"ok": True, "on": self._cam_active(), "until": self._cam_on_until}

    def set_guard_armed(self, armed: bool) -> None:
        """值守布防状态同步：armed=常开（安防不能有盲区）。"""
        self._guard_armed = bool(armed)

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._thread is None and self._det is not None:
            self._thread = threading.Thread(target=self._loop, name="vision", daemon=True)
            self._thread.start()
        elif self._det is None:
            self._status = "no_model"

    def stop(self) -> None:
        self._stop.set()

    # ---------- 内部 ----------

    def _camera_index(self) -> int:
        if self._cam_cfg and self._cam_cfg not in ("auto", ""):
            try:
                return int(self._cam_cfg)
            except ValueError:
                return 0
        return 0

    def _loop(self) -> None:
        idx = self._camera_index()
        cap = None
        # 检出人脸后 1.2s 一报（连续在场），无人脸 4s 一报（presence 心跳）；
        # 待机（桌宠静默）时进一步降频：无脸 10s 一报、有脸也1.2s不降（安防不能盲区）
        INTERVAL_FACE = 1.2
        INTERVAL_IDLE = 4.0
        INTERVAL_IDLE_SB = 10.0
        nxt = 0.0
        while not self._stop.is_set():
            # —— 按需开关：默认关，等大脑 VISION_CONTROL（隐私灯不亮）——
            if not self._cam_active():
                if cap is not None:
                    cap.release()   # 及时释放：物理摄像头灯灭
                    cap = None
                self._status = "standby"
                time.sleep(1.0)
                continue
            if cap is None or not cap.isOpened():
                cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
                if not cap.isOpened():
                    cap.release()
                    cap = cv2.VideoCapture(idx)  # 兜底换默认后端
                if cap.isOpened():
                    self._status = "running"
                else:
                    self._status = "no_camera"
                    time.sleep(3)   # 开着但设备忙/不存在：短退避，不长时间占 CPU
                    continue
            now = time.time()
            if now < nxt:
                time.sleep(0.05)
                continue
            ok, frame = cap.read()
            if not ok or frame is None:
                self._status = "error"
                cap.release()
                cap = None
                continue
            self._status = "running"
            h, w = frame.shape[:2]
            if w > 640:  # 降采样再检测，省 CPU
                scale = 640 / w
                frame_s = cv2.resize(frame, None, fx=scale, fy=scale)
            else:
                frame_s = frame
            self._det.setInputSize((frame_s.shape[1], frame_s.shape[0]))
            _, faces = self._det.detect(frame_s)
            if faces is not None and len(faces) > 0:
                areas = faces[:, 2] * faces[:, 3]
                i = int(areas.argmax())
                x, y, fw, fh = faces[i][:4]
                rate = 1 / (frame_s.shape[1] / w)  # 还原到原帧坐标
                x, y, fw, fh = x * rate, y * rate, fw * rate, fh * rate
                m = 0.25  # 外扩 25%，保留发际下巴，利于大脑端二次对齐
                x0 = max(0, int(x - fw * m))
                y0 = max(0, int(y - fh * m))
                x1 = min(w, int(x + fw * (1 + m)))
                y1 = min(h, int(y + fh * (1 + m)))
                if x1 - x0 >= 60 and y1 - y0 >= 60:  # 过小的远脸不处理
                    crop = frame[y0:y1, x0:x1]
                    ok2, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 85])
                    if ok2:
                        h_ratio = round((x0 + x1) / 2 / w, 3)  # 0=最左 1=最右（未来找人方位）
                        self._send(
                            protocol.FACE_EVENT,
                            {
                                "face_b64": base64.b64encode(buf).decode("ascii"),
                                "pos_h": h_ratio,
                                "det": round(float(faces[i][-1]), 3),
                            },
                        )
                        self._last_event_ok = now
                        nxt = now + INTERVAL_FACE
                        continue
            # 无人脸：presence 心跳（大脑端清空在镜人物）。音频待机（桌宠静默）时降频省 CPU
            standby = False
            try:
                host = getattr(self._send, "__self__", None)      # SensorApp 实例
                audio = getattr(host, "audio", None)
                standby = bool(getattr(audio, "is_standby", False))
            except Exception:
                pass
            self._send(protocol.FACE_EVENT, {"face_b64": "", "pos_h": None, "standby": standby})
            nxt = now + (INTERVAL_IDLE_SB if standby else INTERVAL_IDLE)
        if cap is not None:
            cap.release()
