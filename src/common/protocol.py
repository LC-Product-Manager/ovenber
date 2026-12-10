"""感知端 ↔ 大脑 的 WebSocket 消息协议 v0.1

铁律：感知端只发『事件 + 特征』，绝不发原始音视频流。

预埋能力（现在定义、后期即插即用）：
- DOA_EVENT     二期声源定位（ReSpeaker 麦克风阵列）接入即用
- TTS_STOP/INTERRUPT 打断清理链（Phase 2 全双工打磨）
- 对话引擎整体替换档：sensor 侧 ASR/TTS 通路可被替换为
  audio-in→audio-out 黑盒（Phase 4 全双工语音大模型），协议不感知
"""
from __future__ import annotations

import time
import uuid

VERSION = "0.1"

# —— 消息类型 ——
HEARTBEAT = "heartbeat"               # 双向：在线保活
SPEECH_EVENT = "speech_event"         # 感知→大脑：切好的语音段 + 声纹特征
WAKE_EVENT = "wake_event"             # 感知→大脑：唤醒词命中（KWS 常驻监听）
INTERRUPT = "interrupt"               # 感知→大脑：检测到用户插话（打断）
FACE_EVENT = "face_event"             # 感知→大脑：人脸裁剪小图 + 框坐标
AUDIO_LEVEL = "audio_level"          # 感知→大脑：播放实时电平 0~1（波纹可视化；~30Hz，含限幅+平滑）
DOA_EVENT = "doa_event"               # 感知→大脑：声源方向（二期硬件）
IDENTITY_RESULT = "identity_result"   # 大脑广播：身份识别结果
ASR_RESULT = "asr_result"             # 大脑→感知：识别文本
TTS_PLAY = "tts_play"                 # 大脑→感知：播放合成音频（分段）
TTS_STOP = "tts_stop"                 # 大脑→感知：停播（打断清理链）
TTS_PAUSE = "tts_pause"               # 大脑→感知：暂停音乐段（2026-12-10 T4b 主动汇报让路，进度保留；TTS 播报段不受影响）
TTS_RESUME = "tts_resume"             # 大脑→感知：恢复被暂停的音乐段
VISION_CONTROL = "vision_control"     # 大脑→感知：摄像头按需开关（2026-12-08：默认关闭，临时唤起）
GUARD_ALERT = "guard_alert"           # 大脑→外界：值守告警
CONFIRM_REQUEST = "confirm_request"   # 大脑→UI：高危操作确认弹窗
CONFIRM_RESULT = "confirm_result"     # UI→大脑：用户确认结果


def make(type_: str, device_id: str, data: dict | None = None) -> dict:
    """构造一条协议消息"""
    return {
        "v": VERSION,
        "type": type_,
        "device_id": device_id,
        "ts": round(time.time(), 3),
        "mid": uuid.uuid4().hex[:12],
        "data": data or {},
    }
