"""对话服务：ASR 结果/文字输入 → LLM 流式 → 分句 TTS → 推送到感知端播放。

管线（时序重叠，压首响延迟）：
    LLM(SSE流) ──分句──▶ 播报队列（保序）──每句──▶ edge-tts 合成 → TTS_PLAY 发感知端
打断：感知端 INTERRUPT → 取消当前 turn → LLM 线程停拉 → 清空队列 → TTS_STOP
记忆：内存最近 N 轮（Step 3 升级为 per-user 档案）
"""
from __future__ import annotations

import asyncio
import base64
import json
import queue
import threading
import time

import requests as _rq

from src.brain import db
from src.brain.engines import tts_engine
from src.common import protocol

# ---- 状态 ----
ACTIVE: dict[str, "ChatTurn"] = {}          # device_id -> 进行中的对话
_LOG: list[dict] = []
_LOG_LOCK = threading.Lock()
_MAX_LOG = 200
_MAX_HISTORY = 12                            # 喂给 LLM 的最近轮数

SYSTEM_PROMPT = (
    "你是用户的桌面伙伴「小桌」，性格温暖、机灵、说话像朋友。"
    "你的回复将通过语音播放：保持口语化、自然，单次回答控制在三句话以内（除非用户明确要求详细展开）。"
    "不使用任何 markdown 格式、列表或表情符号。称呼用户的名字（如果已知）。"
    "遇到不确定的事如实说不确定，不编造。"
)
SENTENCE_END = "。！？!?；;\n"
_SENT_TARGET = 64  # 无标点长句强制切分（保流式）


def _log_add(role: str, text: str, source: str, speaker: str = "") -> dict:
    with _LOG_LOCK:
        item = {
            "id": len(_LOG) + 1, "ts": time.time(), "role": role,
            "text": text, "source": source, "speaker": speaker,
        }
        _LOG.append(item)
        if len(_LOG) > _MAX_LOG:
            del _LOG[: len(_LOG) - _MAX_LOG]
        return item


def chat_log(after_id: int = 0) -> list[dict]:
    with _LOG_LOCK:
        return [x for x in _LOG if x["id"] > after_id]


def clear_chat() -> None:
    with _LOG_LOCK:
        _LOG.clear()


class ChatTurn:
    """一次完整对话轮：可被 INTERRUPT 取消"""

    def __init__(self, device_id: str | None, user_text: str, source: str, speaker: dict | None = None):
        self.device_id = device_id
        self.source = source
        self.user_text = user_text
        self.speaker = speaker or {}
        self.cancel = threading.Event()
        self.full_reply = ""
        self.interrupted = False
        self.tts_seq = 0

    # ---------- 发送到感知端 ----------

    async def _send(self, type_: str, data: dict):
        if not self.device_id:
            return
        from src.brain.api.ws import hub

        msg = protocol.make(type_, self.device_id, data)
        try:
            await hub.send_to(self.device_id, msg)
        except Exception:
            pass  # 设备掉线：文字仍在日志，无损

    # ---------- LLM Provider ----------

    @staticmethod
    def _pick_provider() -> dict | None:
        ps = db.get_setting("model_providers", [])
        enabled = [p for p in ps if p.get("enabled")]
        for p in enabled:  # 优先 chat 用途
            if "chat" in (p.get("purposes") or []):
                return p
        return enabled[0] if enabled else None

    def _llm_worker(self, q: "queue.Queue[tuple]" ) -> None:
        """线程：拉 LLM SSE 流 → 分句入队"""
        try:
            p = self._pick_provider()
            if not p:
                q.put(("err", "还没配置大模型（先到管理窗口「模型接入」页添加 DeepSeek 并填好 Key）"))
                return
            from src.common.crypto import unprotect

            key = unprotect(p.get("key_enc", ""))
            url = p["base_url"].rstrip("/") + "/chat/completions"
            with _rq.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": p["model"],
                    "messages": self.messages,
                    "stream": True,
                    "max_tokens": 1024,
                    "temperature": 0.7,
                },
                stream=True,
                timeout=(10, 120),
            ) as r:
                if r.status_code != 200:
                    q.put(("err", f"模型接口返回 {r.status_code}（检查 Key/余额/地址）"))
                    return
                buf = ""
                for raw in r.iter_lines(decode_unicode=True):
                    if self.cancel.is_set():
                        break
                    if not raw or not raw.startswith("data:"):
                        continue
                    payload = raw[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        delta = json.loads(payload)["choices"][0]["delta"].get("content")
                    except Exception:
                        continue
                    if not delta:
                        continue
                    buf += delta
                    self.full_reply += delta
                    # 分句：遇句末标点 或 无标点超长
                    while True:
                        cut = -1
                        for i, ch in enumerate(buf):
                            if ch in SENTENCE_END:
                                cut = i
                                break
                        if cut < 0 and len(buf) >= _SENT_TARGET:
                            cut = _SENT_TARGET - 1
                        if cut < 0:
                            break
                        sent = buf[: cut + 1].strip()
                        buf = buf[cut + 1:]
                        if sent:
                            q.put(("sent", sent))
                if buf.strip() and not self.cancel.is_set():
                    q.put(("sent", buf.strip()))
            q.put(("end", None))
        except _rq.Timeout:
            q.put(("err", "模型响应超时了"))
        except Exception as e:
            q.put(("err", f"{type(e).__name__}"))
        finally:
            q.put(("fin", None))

    # ---------- 主流程 ----------

    async def run(self):
        _log_add("user", self.user_text, self.source, self._speaker_label())
        db.log_event("chat_turn", {"source": self.source, "text": self.user_text[:80],
                                   "speaker": self.speaker.get("name")})

        # —— 身份上下文：本轮说话人（声纹/人脸双模）优先，在镜人像旁证 ——
        from src.brain.api.routes import VISION_STATE

        spk = self.speaker or {}
        p = (VISION_STATE or {}).get("person") or {}
        ident = ""
        profile_hint = ""
        name = spk.get("name") or ""
        iid = spk.get("identity_id") or ""
        if name and spk.get("by") in ("voice", "face"):
            by_txt = "声纹已确认" if spk.get("by") == "voice" else "人脸已确认"
            agree = "，与摄像头人像一致" if spk.get("face_agree") else ""
            ident = f"当前正在和你说话的人是「{name}」（{by_txt}{agree}）。"
        elif p.get("verdict") == "confirmed" and p.get("name"):
            name = p["name"]
            iid = p.get("identity_id") or ""
            ident = f"当前正在和你说话的人是「{name}」（摄像头已确认）。"
        elif p:
            ident = "摄像头前有未被识别的人（可能是陌生人或用户）。"

        # per-user 记忆档案（聊过的偏好）
        if iid:
            try:
                import sqlite3

                c = db._conn()
                row = c.execute("SELECT profile FROM user_profiles WHERE identity_id=?", (iid,)).fetchone()
                c.close()
                if row and row[0]:
                    import json as _j

                    prof = _j.loads(row[0])
                    if isinstance(prof, dict) and prof.get("facts"):
                        profile_hint = " TA的档案：" + str(prof["facts"]) + "。"
            except Exception:
                pass
        hist = chat_log()[-_MAX_HISTORY:-1]  # 除刚插入的 user 之外
        self.messages = (
            [{"role": "system", "content": SYSTEM_PROMPT + (" " + ident if ident else "") + profile_hint}]
            + [{"role": h["role"], "content": h["text"]} for h in hist if h["role"] in ("user", "assistant")]
            + [{"role": "user", "content": self.user_text}]
        )

        q: "queue.Queue[tuple]" = queue.Queue()
        th = threading.Thread(target=self._llm_worker, args=(q,), daemon=True)
        th.start()
        done = False
        while not done:
            if self.cancel.is_set():
                self.interrupted = True
                break
            try:
                kind, val = await asyncio.to_thread(q.get, True, 0.25)
            except queue.Empty:
                if not th.is_alive():
                    done = True
                continue
            if kind == "sent":
                await self._speak(val)
            elif kind == "err":
                self.full_reply = val
                await self._speak(val)
                break
            elif kind == "end":
                done = True
            elif kind == "fin":
                done = True

        if self.interrupted:
            await self._send(protocol.TTS_STOP, {})
            self.full_reply = (self.full_reply + "…[被打断]").strip("…[被打断]")
        _log_add("assistant", self.full_reply or "（空回复）", self.source)
        db.log_event(
            "chat_done",
            {"interrupted": self.interrupted, "reply_len": len(self.full_reply), "source": self.source},
        )

    def _speaker_label(self) -> str:
        """日志展示用：声纹=名字"""
        n = self.speaker.get("name") or ""
        by = self.speaker.get("by") or ""
        if not n and not by:
            return ""
        how = {"voice": "声纹", "face": "人脸"}.get(by, by)
        return f"{how}={n}" if n else how

    async def _speak(self, text: str):
        """一句 → TTS → 发感知端（保序：await 完成再进下一句）。
        无设备在线（纯文字模式）时跳过合成，回复即刻入库。"""
        if self.cancel.is_set() or not text or not self.device_id:
            return
        fmt, data = await asyncio.to_thread(tts_engine.synth, text)
        if self.cancel.is_set():
            return
        if fmt == "mp3" and data:
            self.tts_seq += 1
            await self._send(
                protocol.TTS_PLAY,
                {"seq": self.tts_seq, "fmt": "mp3", "audio_b64": base64.b64encode(data).decode("ascii"), "text": text},
            )


async def run_turn(device_id: str | None, text: str, source: str, speaker: dict | None = None) -> ChatTurn:
    turn = ChatTurn(device_id, text, source, speaker=speaker)
    ACTIVE[device_id or "console"] = turn
    try:
        await turn.run()
    except Exception as e:
        # 兜底：任何新 bug 都要在审计里可见，而不是静默丢对话
        turn.full_reply = turn.full_reply or "（内部出错了，这轮对话没能完成）"
        _log_add("assistant", turn.full_reply, source + "-error")
        db.log_event("chat_error", {"error": f"{type(e).__name__}: {e}", "source": source,
                                    "text": text[:80]})
    finally:
        ACTIVE.pop(device_id or "console", None)
    return turn


def interrupt(device_id: str) -> bool:
    turn = ACTIVE.get(device_id)
    if turn:
        turn.cancel.set()
        db.log_event("chat_interrupt", {"device": device_id})
        return True
    return False
