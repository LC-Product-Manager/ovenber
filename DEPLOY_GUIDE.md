# 小桌 Agent · 部署与实现说明（2026-12-10 迭代）

> **本文档面向负责部署/复现的智能体或工程师。**
> 覆盖范围：`5063d56..346bdd2` 共 9 个 commit 的全部功能改动。
> 目标：不看对话历史，仅凭本文档 + 仓库代码，即可完整部署并验证当前所有功能。

---

## 1. 系统概览

「小桌」是本地优先的桌面语音智能体，三进程架构（Windows，Python 3.12）：

| 组件 | 入口 | 职责 |
|---|---|---|
| 大脑 brain | `src/brain/server.py`（uvicorn，`127.0.0.1:8100`） | LLM 对话、工具执行、HTTP API + WebSocket 事件总线、管理控制台 |
| 感知端 sensor | `src/sensor/main.py` | 麦克风采集、KWS 唤醒词、VAD 收音、ASR 上行、TTS/音乐播放 |
| 桌宠 pet | `src/pet/main.py` | 悬浮光球（状态可视化）、托盘、服务守护 |

- 启停：`.\start.ps1 -NoBrowser` / `.\stop.ps1`（项目根目录）
- 三进程间通信：感知端/桌宠 ←WebSocket→ 大脑（协议见 §5）；大脑内部为模块直调
- 数据：`data/xiaozhuo.db`（SQLite：settings/events/chat_messages/memories 等）；运行日志 `data/run/`
- LLM：OpenAI 兼容接口（控制台「模型接入」页配置 Key），对话协议为自研 `[[TOOL]]` JSON 块（非 Function Calling）
- 语音：ASR/TTS 本地引擎（sherpa-onnx 系）；唤醒词 KWS 模型在 `models/kws/`（缺失则退化为 F9 按键模式）

关键代码地图（本迭代涉及的文件）：

```
src/brain/
├── chat.py              对话回合 ChatTurn：LLM流式→分句TTS→工具循环；系统提示词 SYSTEM_PROMPT
├── media.py             ★新 媒体播放状态机（playing/paused_by），对话优先协议的数据底座
├── idle_report.py       ★新 空闲主动汇报：待汇报池 + 30s 哨兵 + 音乐让路
├── team_run.py          ★新 多智能体并行编排（fan-out/fan-in + 统一汇总注入）
├── subagent.py          子 Agent 池（8 个预置角色：独立人格+工具白名单）
├── task_manager.py      任务流（task_start/confirm/progress/finish，执行态防死循环）
├── server.py            FastAPI 入口（lifespan 启动钩子）
├── api/ws.py            WebSocket 事件总线（DeviceHub、消息分发、_LOOP 事件循环引用）
├── api/routes.py        HTTP API（/api/chat/text、/api/tools/{name} 等）
└── tools/
    ├── registry.py      工具注册表：register/call_tool（超时引擎+资源锁）/extract_blocks（[[TOOL]]+DSML 双通道）
    ├── builtin.py       主力工具（play_music/download_file/weather…）
    ├── external.py      web_search/fetch_url/extract_links/self_diag
    ├── netease_music.py ★新 网易云音乐自研 weapi 直连（搜索/在线播/下载）
    ├── followup.py      ★新 ask_followup 追问超时自动推进
    ├── agent_tools.py   dispatch_agent / dispatch_team / team_status / agents_list
    └── exec_tools.py    ★新 run_python / shell_exec / file_search / browser
src/sensor/
├── main.py              WS 客户端（max_size=32MB）、_recv_loop 消息分发、5s 自动重连
└── audio.py             音频管线：KWS 待机唤醒 / VAD 收音 / 播放循环（暂停/barge-in）
src/brain/engines/
├── asr_engine.py        ASR：FunASR SenseVoice-Small（已去内置重复 VAD）
└── tts_engine.py        TTS：本地 sherpa-onnx MeloTTS 首选 → edge-tts 备用 → SAPI 兜底
src/common/protocol.py   WS 消息类型定义（TTS_PLAY/TTS_PAUSE/TTS_RESUME/INTERRUPT…）
skills/网上找歌/SKILL.md  找歌技能流程（网易云第一顺位）
```

---

## 2. 本迭代功能总览（8 commits → 9 个功能块）

| # | 功能块 | commit | 一句话 |
|---|---|---|---|
| A | 执行工具四件套+自诊断+失败链路 | 5063d56 | run_python/shell_exec/file_search/browser；工具超时引擎；断流续跑 |
| B | 网易云音乐接入 | dd6c0d6 | 自研 weapi 直连：搜索/128k直链/在线播/下载入库，免 Key 免登录 |
| C | DSML 语法兼容 | dd6c0d6 | 模型偶发吐原生 DSML 调用语法导致工具静默丢失 → 解析通道兜底 |
| D | WS 大消息修复 | a8de89e | 音乐 base64 超 websockets 默认 1MB 上限被静默丢弃 → 32MB |
| E | 对话优先协议 P0 | 2613775 | 播放中喊唤醒词秒停收音（barge-in）；媒体状态机；答完先问是否续播 |
| F | 追问超时自动推进 | 0da8c51 | ask_followup：问口味 8s 没答自动推荐；同轮抢跑代码级拦截 |
| G | 空闲主动汇报 | 800bb4c | 用户空闲 30s 补报未汇报任务结果；音乐真暂停让路后自动续播 |
| H | 多智能体并行+统一汇总 | 4477fec | dispatch_team 并行派 N 个子 Agent；资源仲裁锁；fan-in 汇总轮 |
| I | 状态健壮性加固 | 522ff5e | media 并发锁、启动清脏状态、汇报池 30min 保鲜、pause/resume 幂等 |
| J | **语音延迟优化** | 346bdd2 | 端到端 4~7.8s → 约 1.4s：TTS 本地化(MeloTTS)+双模型路由+VAD 0.4s+首句抢切+去重复 VAD |

---

## 3. 功能块详解

### A. 执行工具四件套 + 失败链路（`exec_tools.py`、`registry.py`、`external.py`）

**A1 四个新工具**（全部注册进 `TOOLS`，工具总数 40）：

| 工具 | 功能 | 安全设计 | 注册超时 |
|---|---|---|---|
| `run_python` | 子进程跑 Python 片段拿真实输出 | 工作目录锁 `.temp/sandbox/`；超时杀进程树 | 120s |
| `shell_exec` | 跑系统命令（tasklist/dir/git…） | 命令白名单；底层 `cmd /c` + `Popen(命令行字符串)`；cwd 锁项目内；危险命令两段式令牌 | 320s |
| `file_search` | 全盘/常用目录找文件 | 只读；结果截断 | 45s |
| `browser` | Playwright 8 动作（open/shot/click/fill/text/dom/title/close） | 单会话复用；截图落 `.temp/browser/` | 120s |

**shell_exec 的三个关键坑（复现时务必保留这些写法）**：
1. PowerShell 5.1 在管道重定向下遇 `-参数 数字`（如 `ping -w 1000`）进程秒崩零输出 → 底层用 `cmd /c`
2. `Popen(list)` 会被 `list2cmdline` 转义剥坏内嵌引号 → 传**命令行字符串**
3. `shlex.split` 会吃 Windows 路径反斜杠 → 不用 shlex 拆参

**A2 工具超时引擎**（`registry.py::_run_with_timeout`）：
- 守护线程（daemon=True，挂死不拖住进程退出）跑工具，`join(timeout)` 超时返回 `(False, None)`
- **必须区分「返回 None」与「超时」**：用 `box["done"]` 标志，工具正常返回 None 不算超时
- `register(..., timeout=N)` 每工具自声明；默认 45s；重活：download_file 600 / netease_music 600 / web_search 90 / code_edit 120 / organize+clean 180

**A3 断流续跑**（`chat.py`）：任务执行中（`task_manager.is_executing()`）LLM 返回无工具调用的空回复时，不再让任务挂死——注入 `[system] 继续执行` 指令续跑，`cont_n < 3` 封顶；轮预算动态放宽（任务确认后 3→15 轮）。

**A4 self_diag**（`external.py`）：五路自诊断（net 外网连通/services 三进程状态/logs 最近错误/events 审计尾巴/keys 配置齐否），LLM 排查自身问题用。

### B. 网易云音乐接入（`tools/netease_music.py`，自研 weapi，零新增依赖）

**背景**：pyncm（原主流 Python SDK）已删库+PyPI 下架；NeteaseCloudMusicApi 是 Node 服务不符合 SDK 集成要求。故按公开 web weapi 协议自实现，仅依赖 `requests + pycryptodome`（均为既有依赖）。

**weapi 加密**（固定公开常量，`_weapi()`）：
```
payload JSON → AES-128-CBC(key="0CoJUm6Qyw8W8jud", iv="0102030405060708") → b64
            → AES-128-CBC(key=随机16位BASE62串, 同iv) → b64 → params
随机串逆序 → int → pow(m, 65537, RSA_N) → 256位hex → encSecKey
RSA_N = 00e0b509f6259df8...8e7（256 hex，代码里有全量）
POST https://music.163.com/weapi/... 表单 {params, encSecKey}，附 csrf_token 字段
```

**接口清单（全部实测通过，含踩坑注记）**：

| 步骤 | 端点 | 参数 | 坑 |
|---|---|---|---|
| 预热 | `GET https://music.163.com` | — | 拿 NMTID cookie |
| 游客登录 | `POST /weapi/register/anonimous` | `{username: b64(f"{devid} {dll_encode_id(devid)}"), csrf_token:""}` | **devid 用 `"pyncm!"` 最稳**（随机长串会 400）；成功 code=200，Set-Cookie MUSIC_A |
| 搜索 | `POST /weapi/search/get` | `{s, type:1, limit, offset}` | **别用 `/weapi/cloudsearch/get/web`**——游客态返回 code=50000005 |
| 直链 | `POST /weapi/song/enhance/player/url` | `{ids:[id], br:128000}` | **必须老端点+br=128000 → 返回 mp3**；v1 端点（`/url/v1` + level/encodeType）返回 **m4a，感知端 miniaudio 解不了**；br=320000 会给 320k mp3 但 10MB+ 顶到播放链 12MB 上限 |

- `dll_encode_id(devid)`：字节循环 XOR `b"3go8&$8*3*3h0k(2)2"` → md5 → b64（cloudmusic.dll 逻辑）
- 请求头必带：`Referer: https://music.163.com`、桌面 UA、`X-Real-IP: 118.88.88.88`（防海外 460 风控，国内无害）
- **VIP 行为**：fee=1（VIP 曲）游客态 `url=None` 且无试听片段；fee=0/8 可拿整首。工具如实报错，禁止谎称成功
- **会话管理** `_GuestSession`：模块级单例+线程锁；1 小时内复用；响应 code ∈ {301,401,-2} 时丢弃会话自动重登一次

**工具 `netease_music` 四个 action**：
- `grab`：搜索→`_pick_free` 选曲（fee 0 优先于 8；同组内歌名精确匹配关键词主体 > 包含 > 搜索相关度序）→流式下载到 `music/`（重名加 `(n)`，30MB 上限，<10KB 判废）→返回文案指挥 LLM 立刻 play_music
- `play`：**在线播放不落曲库**——直链流式拉进内存（13MB 上限）→ 复用 TTS_PLAY 通道（seq=900）推感知端 → `media.set_playing`
- `search` / `download`：查候选（带 fee 中文标注）/ 按 song_id 下载入库

**播放链约束**（`builtin.py::play_music` 同款）：音频 >14MB 拒发；感知端 `miniaudio.decode` 只认 **mp3/wav/flac（不支持 m4a/aac）**。

### C. DSML 语法兼容通道（`registry.py::extract_blocks` + `_parse_dsml`）

**故障形态**（真机捕获）：deepseek 系模型偶发弃用 `[[TOOL]]` 约定，输出自家 function-calling DSL：
```
<｜｜DSML｜｜ calls>
<｜｜DSML｜｜ invoke name="play_music">
<｜｜DSML｜｜ parameter name="args" string="false">{"query": "..."}</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>
```
（`｜` 是全角 U+FF5C）。严格通道解析不到 → 该轮工具**静默丢失**（实测：歌下载成功却没人播）。

**修复**：extract_blocks 三通道级联——①严格 `[[TOOL]]`；②含 "DSML" 时正则解析 invoke/parameter 转统一调用（args 按 JSON 解析，解析失败留空参交 call_tool 校验），DSML 原文从正文清除；③含 `{"tool"` 的 JSON 模糊修复通道（应对开标记 glitch 成乱码符）。白盒用真机捕获原文做断言。

### D. WS 大消息修复（`sensor/main.py`）——音乐从未出声的陈年根因

- `websockets` 客户端默认 **max_size=1MB**；整首音乐 base64 后 5~19MB → 1009 拒收 → 连接关断 → `_recv_loop` 的 `except: pass` 静默吞 → 5s 自动重连掩盖 → **零报错零声音**（本地曲库 play_music 从上线起就没真正响过）
- 修复：`websockets.connect(url, open_timeout=10, max_size=32*1024*1024)`；`_recv_loop` 异常必打日志不再静默
- 判据日志：`data/run/sensor-audio.log` 修复后出现 `入队 TTS 段：seq=900 长度=3773396b`

### E. 对话优先协议 P0（barge-in 打断）

**协议**（用户拍板五条之四/五，提示词 5g）：媒体让路（唤醒即停）；答完**先问**是否继续放；换歌流；被打断衔接（结合最近 **20** 条历史理解，禁止重头复述）；对话永远优先于媒体。

**感知端**（`audio.py`）：
- 原设计播放期间 `_kws_cb`/`_vad_loop` 直接丢帧（防自听回环）→ 麦克风全聋，连唤醒词都听不见
- 改：`_kws_cb` 去掉 `_cur_stream` 丢帧条件；`_vad_loop` 播放期间照常 `read(1600)`（防缓冲溢出）但**不做 VAD**（音乐能量会让 RMS 阈值乱触发），改喂 `_barge_detect`
- `_barge_detect`：独立懒加载 KWS 流 `_barge_stream`（与 standby 的 `_kws_stream` **按模式天然互斥**：standby 时 `_vad_in=None` 此路不通，awake 时 `_kws_stream=None` KWS 循环空转——无并发调用同一引擎）；命中判定 `"小桌" in kw`（keywords.txt 注册词）
- `on_barge_in(origin)`：`stop_playback()`（清队列+abort 当前流）→ 发 `INTERRUPT`（幂等，大脑 cancel 活跃轮）→ 发 `WAKE_EVENT {barge:true}` → 转收音
- `_enter_awake(by="barge")`：**不播「我在」ack**（媒体静默即反馈，ack 会盖掉用户打断后紧跟的话）
- KWS 命中分流（`_kws_loop`）：播放中 → barge 路径；空闲 → 原「ack+唤醒」路径

**大脑**：
- `media.py`（新模块）：db setting `media_state = {playing, name, artist, source, paused_by, ts}`；`set_playing`（play_music/netease play 成功后写）、`mark_paused(by)`（ws.py 的 WAKE_EVENT-barge 与 INTERRUPT 分支调用）、`stop()`（play stop 时清）、`prompt_block()`（注入系统提示：在播→「用户说这歌就是指它」；被用户打断暂停→「答完先问要不要继续放《X》」；主动汇报暂停→「系统会自动恢复你不用管」）
- `chat.py`：`_MAX_HISTORY = 20`；系统提示拼入 `media.prompt_block()`
- 恢复播放 = 重新调 play 工具（在线直链有时效，不做断点续传；本地文件从头播）

### F. ask_followup 追问超时自动推进（`tools/followup.py`）

**场景**：换歌问「想听什么类型的」，用户不答 → 8s 后系统注入 `[system]` 指令让 LLM 按偏好记忆自动推荐执行（实测：自动推《天空之城》并说明理由）。

**机制**：
- `_tool_ask_followup(question, timeout=8)`：`threading.Timer` 挂起；`_cur` 状态（模块锁保护）；返回文案含铁律「本轮到此为止禁止同轮再调执行类工具」
- **取消**：`chat.run_turn` 开头统一 `followup.cancel("新对话轮")`——所有对话入口（语音/文字/注入轮）都经过 run_turn，一处挂钩全覆盖；幂等
- **超时 `_fire`**：锁内原子检查挂起态（已取消/被新追问顶替则空转）→ `followup_timeout` 事件 → 经 `ws._loop_ref()` 拿 uvicorn 主循环 → `asyncio.run_coroutine_threadsafe(run_turn(dev, "[system]...自动推荐", "followup_timeout"))`。**注意访问器叫 `_loop_ref` 不是 get_loop**（曾因此静默失败）
- **同轮抢跑代码级拦截**（真机实锤 LLM 会问完口味不等回答直接播歌，提示词管不住）：chat.py 工具循环中 `ask_followup` 执行成功后 `wait_followup=True` → **丢弃同轮后续全部工具调用**（`followup_guard` 事件记录被丢弃项）→ break 结束本轮

### G. 空闲主动汇报（`idle_report.py` + 真暂停协议）

**需求原话**：用户空闲时主动补报之前任务的执行结果；正在放音乐则**先暂停、汇报完再续播**。

**协议**：`TTS_PAUSE`/`TTS_RESUME`（protocol.py）。感知端 `pause_playback()/resume_playback()`（幂等）置 `_pause_play` 标志；`_play_one` 帧循环 `if self._pause_play and music_seg: sleep(0.1); continue`——**真暂停，进度保留**。`_is_music_seg`：`seq==900 or src in ("music","netease")`。**暂停只作用于音乐段，TTS 汇报段照常播**（否则汇报自己卡死自己）。

**待汇报池**：db setting `pending_reports`（≤10 条，带 ts）；入池来源：①对话轮被打断且有工具执行（chat.py 收尾处，kind=interrupted）②team 汇总无法即时投递（kind=team）③预留后台任务。**30 分钟保鲜期**（`REPORT_TTL=1800`，list 时顺手过滤——陈旧残留不得突然播报）。

**空闲哨兵**（守护线程 5s 巡检）触发条件全满足：距最后交互 >30s（`touch()` 在每次 run_turn 开头重置）+ 池非空 + `chat.ACTIVE` 空 + 无追问挂起。触发：先消费池（防重入）→ `_do_report`：`media.pause("主动汇报")` → `run_turn("[system] 空闲汇报指令", "idle_report")` → **finally `media.resume()`**；run_turn 异常则报告塞回池。

**恢复边界**：`media.resume()` 只恢复 `paused_by=="主动汇报"` 的暂停；**用户唤醒打断的暂停必须经用户同意才续播**（协议 5g），两条规则不打架。

### H. 多智能体并行 + 统一汇总（`team_run.py` + 资源锁）

**形态**：Orchestrator-Workers fan-out/fan-in。主控拆任务 → `dispatch_team` 并行派 2~6 个子 Agent → 全部返回后系统注入 `[system]` 汇总轮 → 主控统一口语化汇报（音乐自动让路，继承 G）。

**T5 资源仲裁锁**（`registry.py`，代码级兜底不靠 LLM 自觉）：
```python
_RESOURCE_OF = {web_search/fetch_url/extract_links/download_file/netease_music/weather: "net",
                browser: "browser", code_edit: "editor",
                organize_desktop/clean_disk: "fs", play_music: "player"}
```
`call_tool` 执行段 `acquire/release`（finally 保证释放）；锁等待计入该调用自身超时。**同资源串行**（双路搜索防风控连坐）、**跨资源并行**。本地 db/记忆类工具不锁（SQLite 自带锁）。无嵌套死锁：dispatch 类工具不声明资源，子 Agent 的 call_tool 正常抢锁。

**T6' team_run.py**：
- `dispatch(tasks, timeout=300)` → team_id，**立即返回不阻塞**；后台线程 `_run_team`
- `ThreadPoolExecutor(max_workers=min(4, n))` 并行跑 `subagent.run_agent`（既有执行器零改动复用：独立人格+工具白名单+5轮预算+【结论】协议）
- `as_completed(timeout)` 整组超时：已完成的保留，未完成的如实记超时（不硬杀线程）
- 单 worker 异常不拖累全队（`_one` 包异常→ok:False）
- **fan-in**：`_compose_summary`（✅/❌ + agent + mission + 结论800字）→ `_wait_and_summarize`：最多等 120s 对话空闲（ACTIVE 空+无追问）→ 空闲则 `_do_summary`（media.pause → `run_turn(..., "team_report")` → finally resume）；**一直忙/loop 不可用 → `_defer` 转 idle 池由哨兵补报（绝不抢话）**
- `team_status(team_id?)` 查进展

**dispatch_team 工具**（`agent_tools.py`）：
- **参数容错（真机实锤）**：LLM 会把 tasks 数组序列化成 JSON **字符串**传入 → `isinstance(tasks, str)` 时先 `json.loads`
- 校验：2~6 项；agent 名必须在 `agents_catalog()`；timeout 夹到 60~900
- 返回文案含铁律：「立即告诉用户已分头去办并结束本轮，不要等结果不要轮询」
- 音乐小队白名单已补 `netease_music`（persona 同步改为网易云第一顺位）

**T7 协调协议提示词**（chat.py SYSTEM_PROMPT）：
- `5h 任务协调协议`：默认 FIFO 按提出顺序；优先级自治（明示顺序/紧急 > 安全时效 > 对话中等待者 > 后台排队 > 日常查询；短任务先做）；两种必问（双急互顶只能先做一件 / 顺序有不可逆后果）；工具冲突交给资源锁不用自己协调
- `7b`：独立子任务 → dispatch_team 并行；有依赖 → dispatch_agent 串行
- `7f`：统一汇总纪律（逐项说清、失败如实说原因、只汇报不追问）

### I. 状态健壮性加固（522ff5e）

| 加固 | 位置 | 防的问题 |
|---|---|---|
| media 全部读改写加线程锁 | `media.py::_lock` | 并发双调 pause/resume 双发 TTS_PAUSE（白盒实证只发一次） |
| 启动清脏状态 | `server.py lifespan → media.stop()` | 重启后 db 残留 playing 状态让 LLM 误以为在放歌 |
| 汇报池 30min 保鲜 | `idle_report.REPORT_TTL` | 陈旧残留（测试脚本/旧进程写入）突然播报 |
| pause/resume 幂等 | `audio.py` | 已暂停时重复 TTS_PAUSE 重复打日志 |

### J. 语音延迟优化：4~7.8s → 约 1.4s（346bdd2）

**先定位再动手**（实测数据，避免瞎优化）：

| 环节 | 优化前 | 实测结论 |
|---|---|---|
| LLM 首字（极简 prompt） | 0.32s | 不是瓶颈 |
| LLM 首字（全量 6.8k token prompt） | 0.75s | **不是瓶颈**（曾误判为 prompt 太长，实测证明无需瘦身） |
| **edge-tts 在线合成一句** | **3~5s（最差实测 12s）** | **真凶，占端到端 70%+** |

**六项改动**：

1. **TTS 本地化**（`tts_engine.py` 重写）：sherpa-onnx MeloTTS（VITS，中文+英文，44.1kHz 单说话人）→ 输出 **wav**；edge-tts 降为备用；SAPI 最后兜底。线程数实测：2 线程短句 0.49s / 4 线程 0.39s / **8 线程 0.23s**（取 8）。`max_num_sentences=1` 逐句合成让首句最快出声。启动时由 `server.py::_warm` 预热（加载 ~5s + 空跑一句做图优化）
   - **中文路径免疫（必踩坑）**：sherpa 的 C++ 层（kaldifst 读 `rule_fsts`、ifstream 读 lexicon）打不开含中文的绝对路径，报 `Error opening input stream`。解法 `_ascii_mirror()`：把 model.onnx/lexicon.txt/tokens.txt/4 个 fst 镜像到 `%TEMP%\xiaozhuo-ascii\tts-melo\`（幂等，按文件大小判断是否重拷），实际加载走镜像路径。与 ASR 的 sentencepiece 中文路径问题同病同药
   - 读音规则 `date.fst/number.fst/phone.fst/new_heteronym.fst` 挂到 `rule_fsts`，数字日期才能读对
   - `model.int8.onnx` 在官方包里是 0 字节坏文件，别用，用 `model.onnx`
2. **双模型路由**（`chat.py::_pick_provider(purpose)`）：对话轮 `chat`（deepseek-chat 首字 0.3~0.75s），任务执行态 `task`（deepseek-reasoner，reasoning token 全过完才有正文，1~3s+）；`subagent.run_agent` 里码农小桌走 task，其余子 Agent 走 chat。**每轮动态判定**（`_llm_worker` 内查 `is_executing()`），任务中途 confirm 转执行态也能切过去
3. **VAD 静音收尾 0.8 → 0.4s**（`audio.py::VAD_SIL_SEC`）：省 0.4s 固定等待。代价是语速慢时偶发切尾音，靠 20 条历史兜语义
4. **LLM 首句抢切**（`chat.py::_llm_worker`）：首句未出声前，分句额外认 `，,：:`，第一小句（如「哎，老大，」4 字）立刻去合成——TTS 时间与首句长度成正比，抢切把首声再压 0.3~0.5s
5. **ASR 去重复 VAD**（`asr_engine.py`）：去掉 funasr 的 `vad_model="fsmn-vad"`（感知端 VAD 已切好段并裁掉首尾静音，内部再跑一道纯属重复）；同步去掉 `merge_vad/merge_length_s` 参数（无 VAD 时无意义）。ASR 热态实测 0.10s（rtf 0.039）
6. **下游 fmt 放行 wav**：`chat.py::_speak`、`ws.py`（听不清兜底 seq=1、值守告警 seq=2）、`task_manager.py`（任务播报 seq=800）四处原为 `if fmt == "mp3"` 且硬编码下发 `"fmt": "mp3"` → 改为 `fmt in ("mp3","wav")` 并透传真实 fmt。感知端 `miniaudio.decode` 自动识别格式，零改动

**实测结果**：文字链路首声 **0.76s**（3 轮：0.76/0.76/0.75，极稳）；语音链路推算 = 0.76 + VAD 0.4 + ASR 0.2 ≈ **1.36s**，落在 1~1.5s 目标区间。音乐链路回归正常（fmt 改动不影响 seq=900 音乐通道）。

---

## 4. 提示词协议全集（`chat.py::SYSTEM_PROMPT`，部署后行为的关键）

| 条目 | 内容 |
|---|---|
| 0 | 查证优先：给否定结论（曲库没有/网上下不了）前必须实际调工具查证，禁止凭先验拒绝 |
| 5c | 失败链路四步闭环：超时→验证→记原始错误→重试/换策略（≤2次）→如实上报带方案 |
| 5d/5e | 先列清单再动手；修改前留还原点 |
| 5g | 对话优先协议：媒体让路 / 答完先问是否续播 / 换歌流（问口味必须同轮调 ask_followup，问了就必须等）/ 被打断衔接禁止重头复述 / 主动汇报纪律 |
| 5h | 任务协调协议：FIFO / 优先级自治 / 判断不了才问 / 工具冲突交资源锁 |
| 7 | 多Agent协作：分工判断 / 拆解与并行（dispatch_team）/ 统一汇总（7f） |

---

## 5. WS 协议消息表（`src/common/protocol.py`）

| 类型 | 方向 | 用途 |
|---|---|---|
| `heartbeat` | 双向 | 5s 保活（感知端 15s 未心跳判离线） |
| `speech_event` | 感→脑 | VAD/PTT 切好的语音段（wav base64）→ ASR → 对话轮 |
| `wake_event` | 感→脑 | 唤醒词命中；`data.barge=true` 表示播放中打断（大脑标记 media 暂停） |
| `interrupt` | 感→脑 | 打断：大脑 cancel 活跃轮 + 回发 TTS_STOP + media.mark_paused |
| `tts_play` | 脑→感 | 播放音频段 `{seq, fmt, audio_b64, text}`；**seq=900 或 src∈{music,netease} = 音乐段**（可被暂停/被新音乐顶掉），其余为 TTS 播报段 |
| `tts_stop` | 脑→感 | 停播+清队列 |
| `tts_pause` / `tts_resume` | 脑→感 | ★新 音乐段真暂停/恢复（进度保留；TTS 段不受影响） |
| `audio_level` | 感→脑 | 播放实时电平 30Hz（桌宠波纹） |
| 其余 | — | face_event/vision_control/asr_result/guard_alert 等既有消息不变 |

**大脑侧注入轮 source 标记**（chat_messages 表可查）：`text`（用户文字）/ `voice`（语音）/ `followup_timeout`（追问超时）/ `idle_report`（空闲汇报）/ `team_report`（任务组汇总）。

---

## 6. 部署步骤（从零）

```powershell
# 1. 代码与环境
git clone https://github.com/LC-Product-Manager/ovenber.git xiaozhuo-agent
cd xiaozhuo-agent
python -m venv .venv                       # Python 3.12
.venv\Scripts\pip install -r requirements-base.txt
.venv\Scripts\python -m playwright install chromium   # 仅 browser 工具需要

# 2. 模型文件（不入 git，需按 README 准备）
#    models/kws/       唤醒词 KWS（sherpa-onnx wenetspeech int8 + keywords.txt）→ 缺失退化 F9 按键模式
#    models/asr|tts/   语音识别/合成引擎模型

# 3. 配置
#    启动后浏览器开 http://127.0.0.1:8100 →「模型接入」页填 LLM（OpenAI 兼容 base_url+Key）
#    config/config.yaml 按 config.example.yaml 生成（端口/设备名等）

# 4. 启动（三进程）
.\start.ps1 -NoBrowser        # 停止：.\stop.ps1
```

**依赖说明：本迭代零新增 Python 依赖**。网易云加密用既有 `pycryptodome`（`Crypto.Cipher.AES`），网络用既有 `requests`，WS 用既有 `websockets`（≥13，注意 14.x 默认 max_size=1MB 已在代码显式覆盖）；本地 TTS 用既有 `sherpa-onnx`（KWS 已在用），但**需额外下载 MeloTTS 模型（159MB，不入 git）**：

```powershell
# 目标：models/tts/vits-melo-tts-zh_en/ 内含 model.onnx(162MB) lexicon.txt tokens.txt
#       及读音规则 date.fst number.fst phone.fst new_heteronym.fst
mkdir models\tts -Force
curl.exe -L -o models\tts\melo.tar.bz2 https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-melo-tts-zh_en.tar.bz2
tar -xjf models\tts\melo.tar.bz2 -C models\tts
```

模型缺失不会报错中断：`tts_engine` 自动降级 edge-tts（在线，一句 3~5s，对话明显变慢）。db 开关 `tts_local=false` 可强制用 edge-tts 音色（晓晓）。

**双模型配置（必需，否则语音提速不生效）**：控制台「模型接入」页配两个 provider（可共用同一 Key）：

| 名称 | model | purposes | 用途 |
|---|---|---|---|
| DeepSeek-Chat(快答) | `deepseek-chat` | `chat` | 日常对话/语音轮，首字 0.3~0.75s |
| DeepSeek-Reasoner(深度) | `deepseek-reasoner` | `task` | 任务执行态 + 码农小桌子 Agent，质量优先 |

路由在 `chat.py::_pick_provider(purpose)`：对话轮传 `chat`，`task_manager.is_executing()` 为真时传 `task`；无匹配用途时回退到任意 chat 用途、再回退第一个启用项（只配一个也能跑，仅不提速）。

---

## 7. 功能验收清单（部署后逐项验证）

HTTP 直调工具：`POST http://127.0.0.1:8100/api/tools/{name}`，body 为 args JSON；对话注入：`POST /api/chat/text {"text":"..."}`；日志：`GET /api/chat/log`；事件审计：sqlite `data/xiaozhuo.db` events 表。

| # | 功能 | 操作 | 预期 |
|---|---|---|---|
| 1 | 网易云搜索 | `netease_music {"action":"search","query":"晴天"}` | ok=true，歌曲列表含 id/fee 标注 |
| 2 | 在线播放 | `netease_music {"action":"play","query":"晴天"}` | 感知端出声；sensor-audio.log 出现 `入队 TTS 段：seq=900 长度=数百万b`；events 有 netease_play；db settings.media_state playing=true |
| 3 | VIP 如实拒绝 | 搜到 fee=1 的歌 play | 报「VIP 歌曲游客身份拿不到」，不谎称成功 |
| 4 | barge-in 打断 | 放歌时喊唤醒词（keywords.txt 注册词） | 音乐秒停、无「我在」ack、转收音；events 有 barge_in；media_state paused_by=用户唤醒 |
| 5 | 答完先问续播 | 打断后问「刚才那首歌谁唱的」 | 答歌手 + 主动问「要不要继续放」，**不擅自续播** |
| 6 | 换歌流+超时推荐 | 说「换一首歌」后保持沉默 | 问口味（同轮 ask_followup，不抢跑播歌）→ 8s 后自动推荐并播放（source=followup_timeout 轮） |
| 7 | 追问取消 | 说「换一首」→ 2s 内答「来首安静的」 | 计时作废（events 有 followup_cancel 无 followup_timeout），按答执行 |
| 8 | 空闲主动汇报 | 放歌中，db 塞 pending_reports 一条，沉默 35s | 音乐暂停（audio.log「暂停音乐」）→ TTS 汇报 → 「恢复音乐播放」→ media_state 回到 playing |
| 9 | 多智能体并行 | 发「同时干三件事：查新闻、讲笑话、放轻音乐」 | 主控秒回「已派N个小队」不阻塞；三队日志交错（并行）；team_done 后 [system] 汇总轮统一汇报；音乐让路+续播 |
| 10 | 资源锁 | 并发两路 web_search（或跑白盒） | 同资源串行执行不重叠 |
| 11 | 被打断衔接 | 小桌长回答中喊唤醒词补充要求 | 掐播报、听完、结合 20 条历史衔接回答（不重头复述） |
| 12 | 重启清脏 | playing 状态下重启大脑 | 启动后 media_state 为空（LLM 不会误报在放歌） |
| 13 | 语音首声延迟 | 控制台发「你好，简短回我一句」，同时盯 `data/run/sensor-audio.log` | 发送到出现 `入队 TTS 段：seq=1` 应 **≤1.2s**（实测 0.76s）；语音输入另加 VAD 0.4s + ASR ~0.2s，合计约 1.4s |
| 14 | 本地 TTS 生效 | 查启动事件 `tts_warmed` | state=「已上线」（sherpa-onnx MeloTTS）；若为「本地模型缺失」则模型未下好，已降级 edge-tts（首声会变 3~5s） |
| 15 | 双模型路由 | 查 `/api/providers`；对话一轮后看 events 里的模型调用 | chat 用途→deepseek-chat；任务执行态→deepseek-reasoner |

**白盒测试脚本**在开发机 `.temp/`（不入 git）：test_netease.py(18) / test_dsml_play.py(11) / test_p0.py(22) / test_followup.py(12) / test_idle_report.py(26) / test_t567.py(24) / test_pause_fix.py(10) / test_latency.py（ASR闭环+端到端计时）。部署侧可按 §7 表格用 HTTP API 等价验证。

---

## 8. 已知限制与坑位备忘

1. **VIP/付费歌**：游客态无直链无试听，只能如实告知+推荐免费替代（翻唱/同类）；要听原版需登录态（未实现，预留手机号/扫码登录扩展点）
2. **免费音源音质**：老端点 br=128000 → 128k mp3 整首（约 3~5MB）；播放链上限 14MB（base64 前），320k（10MB+）会顶上限
3. **感知端解码**：miniaudio 只认 mp3/wav/flac；**m4a/aac 播不了**——所有音乐入口已统一走 mp3
4. **搜索源现状**：博查 Key 401 失效（需用户在控制台换 Key）；免 Key 的 360/搜狗时好时坏有风控；网易云接口自身稳定
5. **KWS 音乐中命中率**：barge-in 依赖唤醒词在音乐外放时被识别，代码链路已通（白盒+模拟事件全过），**真人喊话的实际命中率需部署环境实测**（受麦克风/音量影响）；喊不动时的调整方向：播放期间提高 KWS 灵敏度或降低监听期音量
6. **免唤醒直接插话**（不喊唤醒词打断）：未实现——需要 AEC 回声抑制，属二期
7. **子 Agent 并发上限 4 路**；LLM 并发 = 对话 1 路 + team ≤4 路，注意 API Key 的并发/限流配额
8. **`_LOOP` 访问器**：`ws.py::_loop_ref()`（模块级 `_LOOP` 由 device_endpoint 首次连接时赋值）——所有后台线程注入对话轮都靠它；**大脑重启后须有感知端连过一次 `_LOOP` 才非空**，此前 followup/idle/team 的注入会走「事件循环不可用」兜底（转 idle 池，不丢）
9. **进程外脚本慎写 db**：开发机曾发生测试脚本残留 pending_reports 被服务哨兵捡起播报（双 pause 噪音根因）——部署环境无此问题，二次开发时注意
10. **唤醒词**：宣传语「小弟」，实际判定 `"小桌" in kw`（以 `models/kws/keywords.txt` 注册词为准，两处需一致）
11. **本地 TTS 音色**：MeloTTS 只有一个说话人（sid=0，女声），与 edge-tts 晓晓音色不同；想要晓晓就把 db `tts_local` 置 false（代价：每句慢 3~5s）。本地合成对 `「」` 等引号会报 OOV 并忽略，不影响发音
12. **语音延迟已接近物理下限**：当前约 1.4s 的构成是 VAD 0.4 + ASR 0.2 + LLM 首字 0.3~0.75 + TTS 首句 0.23。再往下压需要流式 ASR（边说边识）与真全双工，工程量以周计，收益约 0.3s，不建议现阶段做

---

*文档版本：2026-12-10 · 对应 commit 346bdd2 · 由本轮开发过程实录整理*

> AI生成
