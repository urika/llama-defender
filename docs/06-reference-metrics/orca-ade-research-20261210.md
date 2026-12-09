# Orca 多 Agent 编排产品调研（2026-12-10）

> 问题：调研 Orca（一款多 agent 管理编排的产品）。
> 来源：orca.dev 官网、GitHub `stablyai/orca` 中文 README、Search 结果（2026-12-10）。

## 一、一句话定位

**Orca 是开源的「Agent 开发环境」（ADE，Agent Development Environment）**——一个桌面端 IDE，让你**并排运行多个 AI 编程 agent**，每个在**独立的 git worktree** 中工作，统一在一个界面跟踪、评审、合并。

- 开发方：Stably AI（Y Combinator 支持，旧金山）
- 许可：**MIT，完全开源免费**（GitHub `stablyai/orca`，169k stars 量级展示）
- 平台：macOS / Windows / Linux（Electron 桌面端）+ iOS / Android companion app
- **不自带模型**：你带上已经付费的 agent CLI 订阅（Claude Code / Codex / OpenCode / Grok 等），Orca 只做编排基础设施

## 二、核心能力

| 能力 | 说明 |
|---|---|
| **并行 worktree** | 一个 prompt 分发给多个 agent，各自在隔离 git worktree 运行，比较结果、合并最佳方案——避免多 agent 互相踩踏 |
| **Orca Bots（新特性）** | bot 运行在你的 agent IDE 里，可从 Slack / Linear / GitHub / Gmail / Calendar / Sentry / Vercel / Notion / Webhook 派活；需要你介入时手机或工作树一键接管 |
| **Coordinator / Worker 模式** | 一个 coordinator agent 拆解任务，派给多个 worker（可读只读评审 / 可写带 worktree），`worker_done` 后一个 owner 集成与测试 |
| **终端 / Chat 双模** | GPU 渲染终端（WebGL、无限分屏、重启保留滚动）与 chat UI 随时切换 |
| **内置浏览器 + Design Mode** | 点击 UI 元素直接把 HTML/CSS/截图送进 agent prompt；移动端模拟器让 agent 自己点按测试 |
| **标注 AI Diff** | 在 diff 行上评论发回 agent，评审-编辑-提交闭环 |
| **Orca CLI** | `orca worktree create / snapshot / click / fill` 等——agent 也能驱动 Orca，工作流可脚本化 |
| **远程 / 云** | SSH worktree、远程机器、云 VM；移动 app 随时指挥 |
| **账号与用量追踪** | 查看 Claude / Codex / Grok 用量与重置时间，热切换账号 |
| **插件 / MCP / hooks / skills** | 社区插件（主题、编辑器、语言、面板） |

### 支持的 agent（27 个官方适配 + 任意 CLI agent）
Claude Code、Codex、Grok、Gemini、Cursor、GitHub Copilot、**OpenCode**、Amp、Antigravity、Pi、Hermes、Goose、Auggie、Cline、Continue、Droid、Kilocode、Kimi、Kiro、Mistral Vibe、Qwen Code、Command Code、DeepSeek Harness、**ZCode** 等——**只要能在终端运行就能接入**。

## 三、ADE vs IDE / agent wrapper（官网对比）

| 能力 | Orca | 传统 IDE / wrapper |
|---|---|---|
| Bots 在 Slack/Linear/GitHub 中运行你的 agent | ✅ | ✗ |
| 并行 agent 各自 worktree | ✅ | 部分 |
| 跨平台（mac/Win/Linux） | ✅ | 多 macOS only |
| MIT 开源 | ✅ | ✗ |
| GPU 渲染终端 + 分屏 | ✅ | ✗ |
| 内置 Chromium + design mode | ✅ | ✗ |
| Chat / 终端随时切换 | ✅ | 二选一 |
| 远程服务器 / SSH / 云 VM | ✅ | 有限 |
| Coordinator 跑 worker | ✅ | ✗ |
| Diff 行内评论回传 agent | ✅ | 有限 |
| CLI 驱动环境 | ✅ | 部分 |

## 四、与本仓（llama.cpp 代理栈）的关系——值得关注点

1. **同构问题**：Orca 解决的正是本仓 AGENTS.md 记录过的痛点——"OpenCode 主 agent + N subagent 共用后端时会话塌缩/串行"（DEF-334/339）。Orca 用 **worktree 隔离 + 每个 agent 独立终端**从**客户端侧**规避，本仓用 `session_identity.py` + 并发闸门从**代理侧**解决——两层互补，不冲突。
2. **可接入本仓代理**：Orca 支持 OpenCode / Command Code / ZCode 等——这些客户端在本仓配置中已连 `http://127.0.0.1:4000`。因此 **Orca 可作为上层编排器，本仓代理继续作为唯一模型入口**（AGENTS.md 核心原则不变：客户端只连 :4000）。
3. **Coordinator/Worker 模式 vs swe-eval 批跑**：本仓 swe-eval 的 `run_agent.py` 已实现多实例批跑（见 AGENTS.md §8.1 并发纪律），Orca 的 worker 模式是**桌面交互式**的同类思路；若要引入需评估与现有批跑体系的重叠。

## 五、风险与边界

- **Orca 不提供模型/推理能力**：只编排你已有的 agent 订阅；模型质量/成本仍由客户端和本仓代理决定
- **worktree 隔离不等于内存隔离**：多个 agent 并行打同一个本地后端，仍受 48GB 内存带宽与 `PROXY_MAX_CONCURRENT` 约束（Orca 不解决服务端排队）
- **批跑期禁切引擎/禁动代理**（本仓红线）对 Orca 同样适用
- 官网营销性描述多（"ship 100x"），实际收益需按任务类型验证；第三方反馈提到大仓库 worktree 创建时间与终端布局是当前局限

## 六、下载与安装（macOS，2026-12-10 核对）

最新 release：**v1.4.302**（GitHub API 确认资产存在）。

| 平台 | 直链 |
|---|---|
| **macOS Apple Silicon（M 系列，本机 M5 Pro 用此版）** | `https://github.com/stablyai/orca/releases/latest/download/orca-macos-arm64.dmg` |
| macOS Intel | `https://github.com/stablyai/orca/releases/latest/download/orca-macos-x64.dmg` |
| Windows | `orca-windows-setup.exe`（同 releases 页） |
| Linux | `orca-linux.AppImage`（同 releases 页） |

Homebrew 安装（注意用完整名称；单独的 `orca` 是无关的 Plotly cask）：
```bash
brew install --cask stablyai/orca/orca
brew upgrade --cask stablyai/orca/orca
```
全部构建：https://github.com/stablyai/orca/releases/latest · 官网下载页：https://orca.dev/download

**安装提示**：Orca 不自带模型，需先安装并登录至少一个受支持的 agent CLI（Claude Code / Codex / OpenCode / ZCode 等）；本仓 OpenCode 已配置连本地代理 `:4000`，在 Orca 中选 OpenCode 即可复用本仓模型服务。

## 七、参考
- 官网：https://orca.dev/
- GitHub：https://github.com/stablyai/orca（中文 README：`docs/readme/README.zh-CN.md`）
- 中文站：https://orca.org.cn/
- 多 agent 编排指南：https://orcapods.ai/blog/multi-agent-orchestration
- 评测聚合：https://landscape.jimmysong.io/zh/projects/orca/

---
> 本文为外部工具调研（ranking 类参考材料），非判定依据；与本仓决策冲突时以 AGENTS.md / 实际实测为准。
