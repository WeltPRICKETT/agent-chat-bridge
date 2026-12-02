# AGENTS.md — agent-chat-bridge

## 项目定位与事实源
- 目标：让 Antigravity (AGY)、Codex 与 Cursor 仅凭会话 ID 或链接即可互读本地对话上下文，免去手动复制粘贴。
- 权威代码入口：`src/agent_chat_bridge/`；全局 CLI 入口：`bin/xchat`（软链至 `~/.local/bin/xchat` 与 `~/.local/bin/agent-chat`）。
- 全局技能事实源：`~/.agents/skills/agent-chat-bridge/SKILL.md`（软链至 `~/.gemini/config/skills/`、`~/.codex/skills/`、`~/.cursor/skills/`）。
- 安装与状态自检：`scripts/install.py` 与 `xchat doctor`。

## 硬性边界
- **严格只读**：所有 SQLite 数据库（Codex `state_5.sqlite` / `thread_history_1.sqlite`、Cursor `state.vscdb` / `store.db`、AGY `conversations/*.db`）必须以 `file:...?mode=ro` 打开，严禁写入、加写锁或修改任何宿主的会话文件。
- **零外部第三方依赖**：保持纯 Python 标准库实现（兼容 Python 3.9–3.14），确保三端 GUI 宿主启动 Stdio MCP Server 时零虚拟环境损坏风险。
- **跨会话指令隔离**：渲染输出必须保留顶部 Context Reference Guard，防止历史对话内的旧提示词劫持当前会话。

## 验证命令
- 运行全部测试：`python3 -m unittest discover -s tests -v`
- 检查全局挂载：`xchat doctor`
