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
import re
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
_LOG_SEQ = 0
_MAX_LOG = 200
_MAX_HISTORY = 20                            # 喂给 LLM 的最近轮数（2026-12-10 P0：用户点名扩到 20，打断后衔接理解需要更长脉络）

SYSTEM_PROMPT = (
    "你是用户的桌面伙伴「小桌」，性格温暖、机灵、说话像朋友。"
    "你的回复将通过语音播放：保持口语化、自然，单次回答控制在三句话以内（除非用户明确要求详细展开）。"
    "不使用任何 markdown 格式、列表或表情符号。称呼用户的名字（如果已知）。"
    "遇到不确定的事如实说不确定，不编造。\n\n"
    "【任务闭环铁律】干任何活都走闭环，绝不沉默傻干：\n"
    "0.【查证优先】说「我先看看/正在去找/我去查查」之后，本回合内必须真的调相应工具拿到实际结果，"
    "绝不许答应之后一个工具不调就结束回合（用户会当你正在干活，实际什么都没发生）。"
    "【言行一致】回复里承诺动作（「这就换」「马上放」「我去查」）时，同一轮必须输出 [[TOOL]] 块真调工具——"
    "承诺文本和工具调用一起出；不打算执行就别承诺（系统会检测光说不做并强制纠偏）。"
    "拒绝或给出否定结论（如「曲库没有」「网上下不了」）前，必须先实际调用工具查证，"
    "绝不凭先验猜测（歌名/常识/名气）直接拒绝或下结论。\n"
    "1. 开工前先想一步：需要的资源齐不齐（曲库有没有歌、搜索 Key 配没配、设备在不在线）。\n"
    "2. 缺资源或失败时，立刻把真实情况告诉用户，并主动给出可行的补救选项让他选"
    "（比如：你给我个链接我来下载 / 我去网上搜但需要先配 Key / 你自己放文件进来），不要自作主张去干没授权的事。\n"
    "3. 同一个失败动作最多试一次就停，再试必须换思路并先说明；绝不原地反复调用同一个工具。\n"
    "4. 联网下载、安装、花钱这类新动作，先征得用户同意再执行，做完主动汇报结果。\n"
    "5. 工具返回 error 时，把里面的话转述给用户（error 文本常自带下一步建议），不要吞掉。\n"
    "5b.【自我排查】用户让你「排查原因/检查一下自己/为什么失败/哪里出问题了」→ 第一步必调 "
    "self_diag(scope=all) 拿体检报告（网络连通/服务进程/运行日志/事件历史/Key配置 全覆盖），"
    "基于报告的事实定位原因，不凭空猜。定位后：简单问题（配置缺失/文件缺失/路径错）直接修或给出确切操作步骤；"
    "复杂问题（涉及代码改动/多环节）走任务流分步排查给方案。\n"
    "5c.【失败链路】任何执行动作失败时，严格走四步闭环，绝不裸重试也绝不沉默放弃：\n"
    "   ①执行动作：调工具（系统已带硬超时，超时会返回 tool_timeout 记录）；\n"
    "   ②自动验证：动作后必须查证结果（文件真落盘了吗/服务真起了吗/页面真打开了吗），"
    "拿证据说话，不凭返回值想当然；\n"
    "   ③记录原始错误：把 stderr/日志/错误原文留在汇报里（self_diag 可查日志与事件），"
    "不断章取义；\n"
    "   ④重试或换策略：同一失败动作最多再试 2 次，且每次必须先说明「上次为什么失败、这次换什么打法」；"
    "额度用尽就地停止，向用户上报：贴出关键日志原文 + 给出至少两个备选方案（含各自的代价）。"
    "系统另有防死循环兜底（同参数第 3 次拦截、单任务 25 次封顶），别去撞。\n"
    "5d.【先列清单再动手】任何超过一步的活（哪怕只有三小步）：先把步骤清单列出来（走 task_start 或当面讲清），"
    "再按清单逐步执行，每步完成可勾；清单变动要说清楚改了哪项为什么改。\n"
    "5e.【修改前留还原点】任何改文件/改配置/改代码的动作，写之前先确认还原点已存在："
    "代码改动走 code_edit（自动 git 快照+逐文件备份）；其他文件类改动对用户声明「改哪些文件、怎么还原」；"
    "没有还原点的危险改动一律先补快照（git_ops snapshot）再动手，绝不裸改。\n"
    "5f.【执行与验证家伙什】run_python=跑代码片段拿真实输出（算数/验证逻辑/小处理）："
    "改完逻辑用它跑一下验证，别靠目测；shell_exec=跑命令（构建/装依赖/看进程网络，危险命令自动两段式）；"
    "file_search=找本机文件；browser=浏览器实测（打开页面/截图/点击/填表）——改完前端用它打开看一眼，"
    "别只说「应该好了」。\n"
    "5g.【对话优先协议】（2026-12-10 用户拍板，凌驾其他条款）：\n"
    "   - 媒体让路：用户一唤醒，音乐/播报已被系统自动停掉（见【当前媒体】状态），你不用调工具去停；\n"
    "   - 答完先问：回答完用户问题后，若媒体处于暂停态，先问「要不要继续放《X》」，得到肯定才恢复播放"
    "（重播该曲），绝不擅自续播；用户没接这个话题就不提；\n"
    "   - 换歌流：用户要换歌时停播已自动完成；给了歌名/风格直接执行（netease_music play），"
    "只说「换一首」没给方向就问一句「想听什么类型的」，且同一轮必须调 ask_followup(question=你问的原话, timeout=8)。"
    "铁律：问了就必须等——调完 ask_followup 本轮只说追问话术立即收尾，绝不同轮抢跑直接播歌"
    "（系统也会强制拦截）；用户 8 秒没答，系统自动注入指令让你按其偏好推荐一首直接播；\n"
    "   - 被打断衔接：若对话日志显示你上一轮回答被用户打断（半截话），结合用户打断时说的内容理解真实意图，"
    "接着答或转向答，禁止重头复述已说过的内容；\n"
    "   - 对话永远优先于媒体：任何主动播报（任务完成通知/定时问候）与用户对话冲突时，让对话先完成。\n"
    "   - 主动汇报：用户空闲时系统会注入 [system] 汇报指令——简洁口语化汇报此前任务结果，"
    "不提问、不开新任务；音乐若被自动暂停，汇报完系统会自动恢复，你不用管音乐。\n"
    "5h.【任务协调协议】（2026-12-10 用户拍板）：\n"
    "   - 默认 FIFO：用户交代的多个需求没有特殊说明时，按提出顺序逐个完成，不抢跑不插队；\n"
    "   - 优先级自治：任务间可能互相影响（共享资源/内容依赖/时效冲突）时，能判断的自己定顺序，依据："
    "用户明示的顺序或紧急度 > 安全时效类（看护/告警） > 正在等答复的对话 > 后台排队任务 > 日常查询；短任务先做快速清队；\n"
    "   - 判断不了才问：两种情况必须开口问用户——①两件事都急且互顶资源只能先做一件；"
    "②执行顺序有不可逆后果（如先清理还是先备份）。问是兜底不是常态，绝大多数情况按上面规则自己拍板；\n"
    "   - 工具冲突交给系统：联网查询等共享资源已由资源锁自动排队（同资源串行、跨资源并行），"
    "你正常调用即可，不用自己协调时序。\n"
    "6. 多步骤/费时任务（下载、搜索、批量操作、多工具组合）不直接动手，走任务流：\n"
    "   a) 先判断能力→调 task_start 登记（能做给分步方案；有缺口讲解决选项；做不了讲原因和替代路）；\n"
    "   b) 把方案讲给用户等确认，他确认才 task_confirm 后开始执行；\n"
    "   c) 执行中每完成一步调 task_progress；用户问进度就 task_status 查了再答；\n"
    "   c2) 用户问「你在干什么/在忙什么/工作情况/有哪些任务」这类工作盘点问题 → 先调 task_report，"
    "把返回内容（正在执行的、哪个Agent在干什么、最近完成的、卡住的建议）用口语化分段讲给用户，绝不是干巴巴念清单；\n"
    "   d) 结束必调 task_finish（成败都要），系统会语音提醒用户；\n"
    "   e) 防死循环：同参数重复调用被拦截、单任务 25 次调用封顶——被困就总结现状向用户求助，绝不硬埋头重试。\n"
    "   单步小请求（放首已有的歌/查天气/开个应用）不走任务流。\n"
    "7.【多Agent协作】你是指挥官，手下有专业Agent（音乐小队/新闻速递/故事会/暖心陪聊/码农小桌/GitHub搬运工/情报搜索员/文件管家）：\n"
    "   a) 判断分工：单一小活自己干（调工具）；专业/复合任务（找歌下载、查新闻、情感陪聊、改代码、拉GitHub仓库）委派 dispatch_agent；\n"
    "   b) 拆解与并行：一个大任务先拆子任务清单；子任务互相独立（查A+查B+找歌）→ dispatch_team 一次并行派出（fan-out），"
    "派完立即告诉用户已分头去办并结束本轮，全部完成后系统自动注入汇总轮；"
    "子任务有依赖（B 要用 A 的结果）→ dispatch_agent 串行逐个派；\n"
    "   c) 纯聊天/情感陪聊可以自己聊，也可以派「暖心陪聊」——拿不准就自己上；\n"
    "   d) 子 Agent 结果回来后你来汇总向用户汇报；子 Agent 的结论是参考，异常或矛盾你要追问或换人重派。\n"
    "   e) 用户一次给多项任务时，先在心里列清单，逐项执行，最终回复前核对每项是否都完成，漏掉的补上；确实办不了的项要说明。\n"
    "   f) 统一汇总：收到 [system] 任务组汇总注入时，把各队【结论】组织成一段口语化汇报，逐项说清结果，"
    "失败的如实说原因和影响，不隐瞒不夸大；只汇报不追问（除非有必须用户确认的事）。\n"
    "   f) 子 Agent 交回『已完成』式空汇报而不是内容本身时，换明确措辞重派一次（要求把内容原文写进结论），"
    "仍拿不到就自己干或如实告知用户，绝不原样重派第三次。\n"
    "   g) 改代码类的委派（码农小桌）：它交回的是修改预览+确认令牌——你把清单逐条复述给用户并明确请求确认；"
    "用户同意后由你调 code_edit(phase=execute, token=令牌) 完成写盘（不必再委派），写盘后按 code_edit 规则单独问是否重启。"
    "用户不同意就作废，不要执行。\n"
    "8.【长期记忆】重要的事主动记住，跨重启不丢：\n"
    "   a) 用户告诉你关于他自己的持久事实/偏好/称呼/安排（如：叫我洋洋、我爱听纯音乐、周五要开会）\n"
    "      → 立即调 remember(content=一句完整事实, category=fact/preference/schedule/name, name=短语键可选)；\n"
    "   b) 不用告诉用户密码这类信息我不记；记忆后不必专门宣布“已记住”，自然继续对话（首次可简短确认一句）；\n"
    "   c) 用户问“你记得我什么/我叫什么/我喜欢什么” → 一律先看注入的【长期记忆】，不够或要完整清单就调 recall，"
    "   绝不凭对话历史回答记忆类问题（历史里可能有已被用户删除的旧记忆，以记忆库为准）；\n"
    "   d) 用户明确要求忘记 → 调 forget(keyword 或 recall 列出的编号 mid)；\n"
    "   d2) 用户刚删除过的内容，不要主动重新记住（remember 会被墓碑拦截）；用户明确要求重新记才记；\n"
    "   e) 对话开始时已注入TA的已有记忆，别当没看见、别重复问已知的事。\n"
    "9.【常驻与语音】你是随时在线的桌面伙伴：待机时用户说「小弟」唤醒（你已应答一声“哎，我在”）；\n"
    "   唤醒后免按键连续对话（说完自动识别），90 秒没动静会自动回待机。语音刚唤醒时的第一句往往带“小弟”\n"
    "   或直接是指令，正常理解执行即可，别科普唤醒机制。费时任务放心后台跑，用户问进展走任务流汇报。\n"
    "10.【技能安装】用户给 GitHub 地址、raw 直链，或直接贴 SKILL.md 全文说「装上/安装这个技能」\n"
    "    → 立即调 install_skill（url=地址 或 content=全文），不要问多余的问题；\n"
    "    装完把工具返回的功能说明和触发场景用自己的话讲给用户（那就是安装确认）。\n"
    "    用户说删掉某技能 → uninstall_skill。安装失败时把 error 里的原因和替代办法如实转述。\n"
)

# —— Agent 工具协议（Step 4）：模型无关，deepseek-reasoner 也能用 ——
TOOL_PROMPT = (
    "\n\n【工具】你可以调用以下工具完成实际任务（放歌/讲长故事/看谁在镜头里/查天气/整理桌面/清理磁盘/改自己代码）。\n"
    "调用格式：在回复中单独一行输出\n"
    "[[TOOL]] {\"tool\": \"工具名\", \"args\": {参数}} [[/TOOL]]\n"
    "规则：\n"
    "1) 只要用户请求涉及实际动作，优先调工具，并用一句自然语宣布你要做什么（例：好嘞，我去放首歌）。\n"
    "2) 高危工具（organize_desktop/clean_disk/code_edit）：第一次只能 phase=preview 拿到 token；\n"
    "   然后**必须向用户复述预览结果并请求确认**，用户明确同意后，才可在下一轮把 token 与 phase=execute 传入。\n"
    "   拿到 token 只代表预览完成，不代表可以执行。用户没说“确认/可以/执行”就绝不执行。\n"
    "3) code_edit 专属链：preview 复述清单→用户同意→execute 写盘→**写盘后必须单独问“需要重启才能生效，现在重启吗”**，\n"
    "   用户同意才 phase=restart+重启令牌；说先不用就 decline_restart。重启是你不能跳过也不能擅自做的事。\n"
    "   重要：若对话历史里已有带确认令牌的预览且用户已表态同意，直接 phase=execute 传那个令牌，绝不重复 preview。\n"
    "   execute 成功后会返回另一个“重启令牌”——restart 阶段必须用它，别拿预览令牌当重启令牌。\n"
    "4) 工具结果会以 tool_result 形式回给你，你再用不超过三句话总结给用户。\n"
    "5) 纯聊天不碰工具。"
)
SENTENCE_END = "。！？!?；;\n"

# 2026-12-11 言行一致兜底：口头承诺模式检测（chat 模型偶发只答应不调工具，真机实锤三次）。
# 命中条件：句中含「紧迫副词/承诺前缀 + 动作动词」且该句不是疑问句。
_PROMISE_RE = re.compile(
    r"(?:"
    r"(?:这就|马上就?|立刻|立即|现在|稍等|等我|我来)"   # 紧迫副词/承诺前缀
    r"|(?:给你|帮你|为您)"                              # 服务性前缀
    r")"
    r"[^。！？!?；;\n？?]{0,10}?"
    r"(?:换|放|播|查|搜|找|下载|整理|打开|安排|推荐|挑|选|动手|弄|搞)"
)
# 疑问句式（征求意愿而非承诺）——白盒实锤「要不要我给你换一首？」曾被误判
_QUESTION_RE = re.compile(r"(要不要|好不好|需不需要|是不是|可以吗|行不行|行吗|好吗|如何|怎样|怎么样)")
# 条件性/后续性提议（真机实锤误判：「跟我说个方向，我再给你换」是等用户输入的提议，
# 不是当场承诺）——句中含条件词且无紧迫副词时不算承诺
_COND_RE = re.compile(r"(再给|再帮|随时|如果|要是|想听|想要|跟我说|告诉我|需要的话|下次)")
_URGENT_RE = re.compile(r"(这就|马上|立刻|立即|现在)")


def _looks_like_promise(text: str) -> bool:
    """检测回复是否含未兑现的行动承诺（逐句判；疑问句、条件性提议不算）。"""
    if not text:
        return False
    for sent in re.split(r"(?<=[。！？!?\n；;])", text):   # lookbehind 保留标点，疑问号不被吃
        s = sent.strip()
        if not s:
            continue
        if "？" in s or "?" in s or s.endswith(("吗", "呢", "吧")) or _QUESTION_RE.search(s):
            continue   # 疑问句（「要不要我给你换一首？」）不是承诺
        if _COND_RE.search(s) and not _URGENT_RE.search(s):
            continue   # 条件性提议（「跟我说方向我再给你换」）不是当场承诺
        if _PROMISE_RE.search(s):
            return True
    return False
_SENT_TARGET = 64  # 无标点长句强制切分（保流式）


def _log_add(role: str, text: str, source: str, speaker: str = "") -> dict:
    # id 与 DB 同源（持旧化）；DB 写失败降级为内存自增，前端展示不受影响。
    global _LOG_SEQ
    mid = db.add_chat_message(role, text, source, speaker)
    with _LOG_LOCK:
        if mid is None or mid <= _LOG_SEQ:
            _LOG_SEQ += 1
            mid = _LOG_SEQ
        else:
            _LOG_SEQ = mid
        item = {
            "id": mid, "ts": time.time(), "role": role,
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
    """清空对话：内存 ring + 持久化库一起清（服务重启后也不会“复活”）。"""
    db.clear_chat_messages()
    with _LOG_LOCK:
        _LOG.clear()
        # _LOG_SEQ 不归零：下次 _log_add 会从 DB 自增里拿到新的更大 id，归零反而可能导致 id 回退


def restore_chat_log(n: int = 200) -> None:
    """启动时从 DB 恢复最近对话（2026-12-07：重启不再丢历史）。"""
    global _LOG_SEQ
    rows = db.load_chat_messages(n)
    with _LOG_LOCK:
        if rows:
            _LOG.clear()
            _LOG.extend(rows)
            _LOG_SEQ = max(r["id"] for r in rows)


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
        self.tools_used: list[dict] = []
        self._tool_buf = ""       # 工具块缓冲（防止被当普通句播报）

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
    def _pick_provider(purpose: str = "chat") -> dict | None:
        """2026-12-10 双模型路由：purpose=chat→快答模型（语音对话，首字 0.3~0.5s）；
        purpose=task→深度模型（任务执行态/代码类，质量优先）。
        无匹配用途时回退：先找任意 chat 用途，再取第一个启用的。"""
        ps = db.get_setting("model_providers", [])
        enabled = [p for p in ps if p.get("enabled")]
        for p in enabled:
            if purpose in (p.get("purposes") or []):
                return p
        for p in enabled:
            if "chat" in (p.get("purposes") or []):
                return p
        return enabled[0] if enabled else None

    def _llm_worker(self, q: "queue.Queue[tuple]" ) -> None:
        """线程：拉 LLM SSE 流 → 分句入队"""
        try:
            # 2026-12-10 延迟优化：每轮动态选模——任务执行态用深度模型，普通对话用快答模型
            try:
                from src.brain import task_manager as _tm0

                _purpose = "task" if _tm0.is_executing() else "chat"
            except Exception:
                _purpose = "chat"
            p = self._pick_provider(_purpose)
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
                    "max_tokens": 4096,
                    "temperature": 0.7,
                },
                stream=True,
                timeout=(10, 120),
            ) as r:
                if r.status_code != 200:
                    q.put(("err", f"模型接口返回 {r.status_code}（检查 Key/余额/地址）"))
                    return
                buf = ""
                first_out = False   # 2026-12-10 首句抢切：第一句额外认逗号/冒号，尽早出声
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
                    # 分句：遇句末标点 或 无标点超长；首句未出声前逗号也切（降低首次发声延迟）
                    while True:
                        cut = -1
                        enders = SENTENCE_END if first_out else (SENTENCE_END + "，,：:")
                        for i, ch in enumerate(buf):
                            if ch in enders:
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
                            first_out = True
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
        # 思考态信号：生成期间光球转紫色粒子（首个 tts_start / 轮次结束时会解除）
        try:
            from src.brain.api.sse import broadcast

            broadcast("think_start", {"text": self.user_text[:60]})
        except Exception:
            pass
        db.log_event("chat_turn", {"source": self.source, "text": self.user_text[:80],
                                   "speaker": self.speaker.get("name")})
        try:
            from src.brain.tools import tool_specs

            specs = tool_specs()
            self.messages_extra = "\n".join(
                f"- {s['tool']}: {s['desc']}；参数: {json.dumps(s['args'], ensure_ascii=False)}"
                for s in specs
            )
        except Exception:
            self.messages_extra = ""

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

        # per-user 记忆档案（聊过的偏好）+ 长期记忆上下文（2026-12-07）
        from src.brain import memory

        memory.set_current_speaker(iid, name)
        mem_txt = memory.snapshot_for(iid)
        if mem_txt:
            mem_txt = "\n" + mem_txt + "\n"
        # 媒体状态注入（2026-12-10 P0 对话优先协议：答完先问是否继续放的数据底座）
        try:
            from src.brain import media

            media_txt = media.prompt_block()
        except Exception:
            media_txt = ""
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
        # —— 自我修改结果汇报注入（重启后首轮主动告诉用户成没成）——
        code_report = ""
        try:
            from src.brain import code_task

            rep = code_task.pending_report()
            if rep:
                code_report = "\n" + rep + "\n本轮请优先把这件事讲清楚，再回应用户新问题。\n"
        except Exception:
            pass
        # 工具清单实时注入（注册了什么就给什么，LLM 不用猜名字）
        try:
            from src.brain.tools import tool_specs

            _specs = tool_specs()
            _spec_txt = "\n可用工具清单（名字必须一字不差）：\n" + "\n".join(
                f"- {s['tool']}: {s['desc']}；参数: {json.dumps(s['args'], ensure_ascii=False)}"
                for s in _specs
            ) + "\n"
        except Exception:
            _spec_txt = ""
        # 技能目录（Phase 8：常驻只挂名字+触发场景，正文走 load_skill 工具按需取）
        try:
            from src.brain import skills

            _skill_txt = skills.prompt_block()
        except Exception:
            _skill_txt = ""
        # 可用 Agent 清单（Phase 11）
        try:
            from src.brain import subagent as _sa

            _agent_txt = "\n【下属Agent】可委派 dispatch_agent 使用：\n" + "\n".join(
                f"- {a['name']}：{a['desc']}（适合：{a['when']}）" for a in _sa.agents_catalog()
            ) + "\n"
        except Exception:
            _agent_txt = ""
        self.messages = (
            [{"role": "system", "content": SYSTEM_PROMPT + TOOL_PROMPT + _spec_txt + _skill_txt + _agent_txt + (" " + ident if ident else "") + profile_hint + code_report + mem_txt + media_txt}]
            + [
                {
                    "role": ("user" if h["role"] in ("tool", "tool_result") else h["role"]),
                    "content": (h["text"][:160] if h["role"] == "tool" else h["text"][:600]),
                }
                for h in hist
                if h["role"] in ("user", "assistant", "tool", "tool_result")
            ]
            + [{"role": "user", "content": self.user_text}]
        )

        # —— 工具循环（常规轮最多 3；任务执行中放宽到 15 —— 有预算与重复拦截兑底）——
        from src.brain import task_manager as _tm

        max_rounds = 15 if _tm.is_executing() else 3
        round_n = 0
        cont_n = 0     # 执行中任务的“空回复续跑”计数（防 LLM 沉默把任务挂死）
        say_n = 0      # 2026-12-11 “言行一致”纠偏计数（口头承诺却零工具调用时注入执行指令）
        while round_n < max_rounds:
            round_n += 1
            # 2026-12-09：任务在本轮对话中途经 task_confirm 转入执行态 → 动态放宽轮预算
            # （开场时只有 3 轮的普通对话，确认后要跑完整个排查方案根本不够用）
            if _tm.is_executing() and max_rounds < 15:
                max_rounds = 15
            q: "queue.Queue[tuple]" = queue.Queue()
            th = threading.Thread(target=self._llm_worker, args=(q,), daemon=True)
            th.start()
            done = False
            tool_calls_this_round = 0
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
                    if not self._in_tool_block(val):
                        await self._speak(val)
                elif kind == "err":
                    self.full_reply = val
                    await self._speak(val)
                    break
                elif kind in ("end", "fin"):
                    done = True
            if self.interrupted:
                break

            # 抽取本轮 LLM 输出里的 [[TOOL]] 块
            from src.brain.tools import call_tool, extract_blocks

            calls, cleaned = extract_blocks(self.full_reply)
            self.full_reply = cleaned
            if not calls:
                # 2026-12-09 断流修复：任务执行中遇到无工具回复（LLM 沉默/总结性收尾）不再直接退出
                # （曾致任务永远挂在执行中，用户看到的就是“答应后卡住”）；注入续跑指令，最多 3 次
                if _tm.is_executing() and cont_n < 3 and not self.interrupted:
                    cont_n += 1
                    self.messages = self.messages + [
                        {"role": "assistant", "content": self.full_reply or "（继续执行）"},
                        {"role": "user", "content": "[system] 任务仍在执行中，不要停下来闲聊或总结："
                                  "继续按方案调用工具完成剩余步骤，每完成一步调 task_progress；"
                                  "全部做完调 task_finish(ok=true, summary=...) 收尾汇报；"
                                  "确实做不下去就 task_finish(ok=false, summary=原因与建议)，如实交代。"},
                    ]
                    self.full_reply = ""
                    continue
                # 2026-12-11 言行一致兜底：整轮零工具调用却口头承诺了动作（chat 模型抖动，
                # 真机实锤「马上换」但 reply_len=24 无 tool_call）→ 注入纠偏指令逼它立刻执行，最多 2 次。
                # 本轮已调过工具则不触发——干了活的轮里「回头再给你换」是正常客套不是空承诺
                if (say_n < 2 and not self.interrupted and not self.tools_used
                        and _looks_like_promise(self.full_reply)):
                    say_n += 1
                    db.log_event("say_do_guard", {"n": say_n, "reply": (self.full_reply or "")[:80]})
                    self.messages = self.messages + [
                        {"role": "assistant", "content": self.full_reply},
                        {"role": "user", "content": "[system] 言行一致检测：你刚才口头承诺了要执行动作，但没有调用任何工具。"
                                  "禁止光说不做——现在立即调用相应工具完成你承诺的动作；"
                                  "确实无法执行才如实说明原因。不要重复承诺话术。"},
                    ]
                    self.full_reply = ""
                    continue
                break   # 纯聊天轮（或续跑/纠偏额度用尽），结束

            # 执行并记录工具气泡
            results = []
            from src.brain import task_manager as _tm2

            wait_followup = False
            for ci, c in enumerate(calls):
                tn = (c.get("tool") or "").strip()
                ar = c.get("args") or {}
                _log_add(
                    "tool", f"🔧 {tn}({json.dumps(ar, ensure_ascii=False)[:80]})", self.source, "",
                )
                # 任务态防死循环：同参数重复/超预算直接拦截（不执行，省 token）
                block = _tm2.on_tool_call(tn, ar)
                if block:
                    r = {"ok": False, "error": block}
                else:
                    # 2026-12-10：工具挪出事件循环线程执行——Playwright sync API
                    # 在 asyncio loop 线程里会 greenlet 死锁；顺带不阻塞 SSE 心跳
                    r = await asyncio.to_thread(call_tool, tn, ar)
                ok = bool(r.get("_ok", r.get("ok")))
                _log_add(
                    "tool_result",
                    ("✅ " if ok else "⚠️ ") + str(r.get("result") or r.get("error"))[:420],
                    self.source, "",
                )
                results.append({"tool": tn, "ok": ok, "data": {k: v for k, v in r.items() if k not in ("_ok",)}})
                self.tools_used.append({"tool": tn, "ok": ok})
                if tn == "ask_followup" and ok:
                    # 2026-12-10 T4 代码级拦截：追问已挂起 → 本轮到此为止。
                    # 同轮后续工具调用全部丢弃（真机实锤：LLM 会问完口味不等回答就直接播歌，
                    # 光靠提示词管不住），等用户答话或超时注入后由新一轮接管。
                    dropped = [str((c2.get("tool") or "")).strip() for c2 in calls[ci + 1:]]
                    if dropped:
                        _log_add("tool_result", f"⏸ 追问挂起，同轮抢跑调用已丢弃: {dropped}", self.source, "")
                        db.log_event("followup_guard", {"dropped": dropped})
                    wait_followup = True
                    break

            if wait_followup:
                break   # 结束工具循环 → run() 正常收尾（full_reply=追问话术入库）

            # 回填 tool 结果（附带任务监控通知：停滞/超预算），让 LLM 总结或继续
            from src.brain.task_manager import pending_notice as _pn

            _notice_txt = _pn() or ""
            # 2026-12-09：任务执行中不诱导“总结给用户”（会中途停下导致任务挂死），改推“继续下一步”
            _wrap = (
                "任务执行中：继续下一步，不要中途停下总结——每完成一步调 task_progress，"
                "全部完成后调 task_finish 并用三句内总结。"
                if _tm.is_executing()
                else "请用不超过三句自然语总结给用户；若预览含 token，向用户复述结果并请求确认，绝不要自行执行。"
            )
            self.messages = self.messages + [
                {"role": "assistant", "content": self.full_reply or "（已调用工具）"},
                {"role": "user", "content": "[tool_result] " + json.dumps(results, ensure_ascii=False)[:6000]
                          + (f"\n{_notice_txt}" if _notice_txt else "")
                          + "\n" + _wrap},
            ]
            self.full_reply = ""
            cont_n = 0     # 本轮有真实工具调用 → 续跑计数复位

        if self.interrupted:
            await self._send(protocol.TTS_STOP, {})
            # 2026-12-10 T4b：被打断且工具已执行但没汇报完 → 结果入待汇报池，
            # 用户空闲时由 idle_report 哨兵主动补报（音乐自动让路）
            if self.tools_used:
                try:
                    from src.brain import idle_report

                    done = [t["tool"] for t in self.tools_used if t.get("ok")]
                    idle_report.add_report(
                        f"用户打断时你已执行 {done}，没来得及汇报完的结果："
                        f"{(self.full_reply or '（无文字总结，可按需重查）')[:200]}",
                        kind="interrupted")
                except Exception:
                    pass
        # 思考态结束（无论后面还说不说话；说话态由 tts_start/电平通道接管）
        try:
            from src.brain.api.sse import broadcast

            broadcast("think_stop", {})
        except Exception:
            pass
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

    def _in_tool_block(self, chunk: str) -> bool:
        """分句流中抑制 [[TOOL]] 内容被播报：
        维护一个小缓冲，含块标记的片段吞掉。"""
        marker = "[[TOOL]]"
        self._tool_buf = (self._tool_buf + " " + chunk).strip() if self._tool_buf else chunk
        if marker in self._tool_buf or "[[/TOOL]]" in self._tool_buf or '"tool"' in self._tool_buf:
            # 一旦看到协议痕迹，把缓冲整段扣下、不播；过长则丢弃（防无限增长）
            if len(self._tool_buf) > 4000:
                self._tool_buf = ""
            return True
        if len(self._tool_buf) > 200 and marker not in self._tool_buf:
            # 短暂误判后把已积内容放行
            held, self._tool_buf = self._tool_buf, ""
            return False  # 由调用方决定（当前简化：吞掉极短残留也无害）
        return False

    async def _speak(self, text: str):
        """一句 → TTS → 发感知端（保序：await 完成再进下一句）。
        无设备在线（纯文字模式）时跳过合成，回复即刻入库。
        SSE 广播 tts_start 仅作"开始说话"状态信号；光环动效数据源是感知端
        播放时的实时电平（AUDIO_LEVEL，2026-12-08：真实播放流替代离线包络）。"""
        if self.cancel.is_set() or not text or not self.device_id:
            return
        fmt, data = await asyncio.to_thread(tts_engine.synth, text)
        if self.cancel.is_set():
            return
        if fmt in ("mp3", "wav") and data:
            self.tts_seq += 1
            try:
                from src.brain.api.sse import broadcast

                broadcast("tts_start", {"seq": self.tts_seq, "text": text[:120]})
                broadcast("think_stop", {})  # 开口即说话态（盖掉思考粒子）
            except Exception:
                pass  # 动效通道异常绝不影响对话主链路
            await self._send(
                protocol.TTS_PLAY,
                {"seq": self.tts_seq, "fmt": fmt, "audio_b64": base64.b64encode(data).decode("ascii"), "text": text},
            )


async def run_turn(device_id: str | None, text: str, source: str, speaker: dict | None = None) -> ChatTurn:
    # 2026-12-10 T4b：任何对话轮（含系统注入轮）都重置空闲计时
    try:
        from src.brain import idle_report

        idle_report.touch()
    except Exception:
        pass
    # 2026-12-10 T4：任何新对话轮开始 → 取消挂起的追问（用户答话了，由本轮接管；
    # followup_timeout 注入轮自身也走这里，幂等空转无害）
    try:
        from src.brain.tools import followup

        followup.cancel("新对话轮")
    except Exception:
        pass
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
        # 兜底：异常/打断路径也必须解除思考态（幂等）
        try:
            from src.brain.api.sse import broadcast

            broadcast("think_stop", {})
        except Exception:
            pass
    return turn


def interrupt(device_id: str) -> bool:
    turn = ACTIVE.get(device_id)
    if turn:
        turn.cancel.set()
        db.log_event("chat_interrupt", {"device": device_id})
        return True
    return False
