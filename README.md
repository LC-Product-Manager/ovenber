# 小桌 Agent（xiaozhuo-agent）

本地优先的桌面智能体：大脑（FastAPI）+ 感知端（摄像头/麦克风）+ 管理控制台（浏览器）。
语音对话（本地 ASR）· 人脸身份 · AI 工具调用（整理/清理/值守）。

## 日常操作

| 动作 | 命令 |
|---|---|
| 启动 | `.\start.ps1` → 浏览器开 http://127.0.0.1:8100 |
| 停止 | `.\stop.ps1` |
| 改代码后同步到云端 | `.\push_to_cloud.ps1`（首次需 `-Url <仓库地址>`） |
| 在另一台电脑取回改动 | `.\pull_from_cloud.ps1`（加 `-Restart` 同步后自动重启服务） |

## 新电脑完整恢复（按序执行，约 15 分钟）

1. 从 GitHub/Gitee 仓库页「Code → Download ZIP」解压到任意目录（或对旧目录跑 `.\pull_from_cloud.ps1`）
2. `.\setup.ps1 -Gpu`（建 venv + 自动装 cu121/cu128 依赖，无 N 卡自动 CPU）
3. `.\download_models.ps1`（人脸 37MB + SenseVoice 937MB，断点可续）
4. `.\start.ps1` → 浏览器配置模型接入页填 API Key（DPAPI 绑机，每台机器各填一次）

## 云端同步纪律（写进 .gitignore，勿改）

- **进云端**：只有源码与脚本（约 0.2MB）
- **不进云端**：`data/`（人脸/声纹生物特征、记忆——隐私红线）、`models/`（937MB，新机脚本重下）、`.venv/`、`config/config.yaml`（个人配置）、令牌文件
- 两台机器各自维护身份库与 API Key；跨机搬家建议在新机重新注册人脸（设备画质差异影响识别率）

## 更多文档

- 架构与阶段计划：见代码各模块 docstring（src/brain、src/sensor）
- 测试与验收：`selfcheck`（setup.ps1 自动跑）

> AI生成

## 自我修改工作台

- 授权：管理控制台「编程」页打开开关，未授权时工具会直接拒绝
- 预览确认：先 preview 拿到改动清单与令牌，逐条核对后再 execute
- 重启生效：写盘只是落文件，需 restart 重启服务才真正生效
- 回滚：改动不满意可随时 rollback，撤销最近一次修改

## MCP 服务器（config/mcp.json）

- 在 `config/mcp.json` 的 mcpServers 里加条目（`command/args/env`，与主流格式兼容），`enabled: true` 后重启服务
- 其工具自动桥接进小桌工具表（命名 `mcp_<服务器>_<工具>`），对话里直接说就能调
- 状态与连接情况在管理窗口「模型接入」页底部查看；预置 echo-test（自检）、filesystem、博查示例

## 技能（skills/）

- 每个技能一个文件夹：`skills/<名字>/SKILL.md`（front-matter 写 name/description/trigger，正文写执行指令）
- 小桌对话时目录常驻提示，匹配到触发场景自动调 load_skill 取回正文照办
- 启停开关在「模型接入」页底部；技能随源码进云端

## Git 版本保险丝（对话直用）

- 说「拍个快照」→ 全量存档（隐私目录被 .gitignore 挡住，生物特征绝不入库）
- 说「最近改了什么」→ 未提交改动概览；说「提交历史」→ 可回退的版本列表
- 说「回退到 ×××」→ 两段式：先给预览和确认令牌，你确认才执行；执行前自动拍保底快照并打 tag，**回退本身随时可反悔**
- 自我修改（编程页/code_edit）写盘前自动打 git 保护点
- 说「推送云端」→ 同步仓库（需你明确要求）

> AI生成
