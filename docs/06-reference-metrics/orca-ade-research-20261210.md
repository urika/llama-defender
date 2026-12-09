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

## 四、五类场景能力矩阵（协作编程 / 设计 / 测试 / 信息收集 / 决策）

> 基于 orca.dev 官网演示与能力表整理（2026-12-10）。Orca 是**编排层而非模型**——以下每项能力都由它调度的底层 CLI agent 完成；Orca 提供隔离、派单、评审、集成、界面与自动化。

### 总览

| 场景 | Orca 的核心作用 |
|---|---|
| 协作编程 | worktree 隔离 + Coordinator/Worker 拆解 + diff 行内评审回传 |
| 设计 | 内置浏览器 Design Mode 点选元素喂给 agent + 拖拽图片 + 移动端模拟器 |
| 测试 | 模拟器 / Computer Use 让 agent 自测 + 定时 flaky-test 自动化 sweep |
| 信息收集 | Bots 接 Slack/Linear/GitHub/Gmail/Sentry/Notion/Webhook + 跨工作区 Search |
| 决策 | 并行结果对比 + 人工介入队列 + 用量/账号数据辅助取舍 |

### 1. 多 agent 协作编程（最强项）
- **Worktree 隔离**：一条 prompt 分发给多个 agent，各自在独立 git worktree 工作，互不踩踏（官网："multiple agents can work side by side without interfering with each other"）。
- **Coordinator / Worker 模式**：coordinator 拆任务 → 派给多个 worker（评审者只读、写作者带 worktree）→ 等 `worker_done` → **一个 owner 集成并测试**。官网示例：修 `ACME-412` 时把"税务规则"给 Codex worker、"EU 促销测试"给 Grok worker，coordinator 自己同步更新 changelog。
- **Orca CLI 可编程派活**：`orca worktree create --name promo-tests --agent grok --prompt "..."`——agent 自己也能建 worktree、启 worker。
- **Diff 行内评论**：在 AI diff 某行写评论直接回传 agent，形成"评审→改→提交"闭环。
- **Split Anything**：agent / 终端 / 浏览器 / diff 任意分屏并排。
- **跨仓库会话**：建一个含多个 repo 的顶层文件夹，在一个 chat 里让 agent 跨三个 repo 工作（官网工程师推荐用法）。
- **边界**：worktree 只解决文件/分支互不干扰，**不解决服务端排队**——多 agent 仍共用后端，受 48GB 与 `PROXY_MAX_CONCURRENT` 约束。

### 2. 设计
- **Design Mode**：在内置 Chromium 中点任意 UI 元素，自动复制其 HTML / styles / selector 粘贴进 agent chat；可截图（官网示例 `pnpm e2e:shots` → `checkout.png`）。
- **拖拽素材**：从资源管理器或 Finder 把文件/图片直接拖进 agent prompt。
- **富预览**：图片 / PDF / Markdown 在工作区内直接打开，紧挨生成它的 agent。
- **Excalidraw 插件**：在 Orca 编辑器里画 / 改架构图。
- **语音输入**：快捷键按住说话，转写进 prompt / 终端。
- **边界**：是"把设计意图精确喂给 agent + 即时看结果"的辅助，**不替代设计决策**。

### 3. 测试
- **移动端模拟器**：iOS Simulator / Android emulator 并排，让 agent 自己点、填、断言（`orca emulator tap / type / ax`）；官网示例 agent 在 iPhone 17 Pro 上测注册流程。
- **Computer Use**：无 CLI/API 时 agent 看并驱动桌面应用与外部浏览器（`orca computer get-app-state` / `set-value`），如在 Safari 里试加拿大邮编。
- **Automations（定时 sweep）**：排期"重跑 flaky e2e 并开 PR 修最严重那个"、夜间依赖升级、每周 triage——测试可无人值守。
- **测试闭环**：worker 自报"27 tests pass / WebKit 38/38"，配合 diff 评审。
- **边界**：模拟器 / Computer Use 是 UI 级验证，覆盖不了特定硬件/内网环境；自动化 sweep 开的 PR 仍需人 review。

### 4. 信息收集
- **Bots + 连接器**：bot 可从 **Slack / Linear / GitHub / Gmail / Google Calendar / Sentry / Vercel / Notion / Webhook** 接活，并通过 **MCP 反向写回**（建 issue、移状态、发 digest）。
- **典型工作流**：agent 读"最近三个 PR"生成交接摘要；读 PR 写 release notes；从 Linear 新 bug 自动复现（WebKit）并归类；"Scout" bot 盯 `#eng` 频道、早 9 点发 bug digest。
- **Orca Search / Jump Anywhere**：跨所有工作区与主机搜文件/标签页，一键跳转。
- **边界**：Orca 本身**不做检索算法**——价值在"把外部系统事件/上下文路由给合适的 agent"，搜索与摘要由底层 agent 完成。

### 5. 决策
Orca 提供**决策界面与信息**，而非替人决策：
- **并行结果对比**：同一 prompt 多 worktree 跑完并排看，选最佳方案合并。
- **人工介入队列（Needs you）**：bot 卡住时手机/工作树一键接管——"when a bot needs you, its worktree is one tab away"，决断权留给人。
- **Diff 行内评论**：评审意见直接回写，作为下一轮修改的决策输入。
- **用量 / 账号数据**：显示 Claude/Codex/Grok 的 session/weekly 用量与重置时间、多账号热切换——为"用哪个订阅/账号"提供成本依据。
- **Triage 类 bot**：自动分类分派（ENG-479 转支付组、ENG-470 标重复关闭）。
- **边界**：最终判断（合并哪个、是否上线、预算分配）始终在人；coordinator agent 只执行与汇总。

## 五、与本仓（llama.cpp 代理栈）的关系——值得关注点

1. **同构问题**：Orca 解决的正是本仓 AGENTS.md 记录过的痛点——"OpenCode 主 agent + N subagent 共用后端时会话塌缩/串行"（DEF-334/339）。Orca 用 **worktree 隔离 + 每个 agent 独立终端**从**客户端侧**规避，本仓用 `session_identity.py` + 并发闸门从**代理侧**解决——两层互补，不冲突。
2. **可接入本仓代理**：Orca 支持 OpenCode / Command Code / ZCode 等——这些客户端在本仓配置中已连 `http://127.0.0.1:4000`。因此 **Orca 可作为上层编排器，本仓代理继续作为唯一模型入口**（AGENTS.md 核心原则不变：客户端只连 :4000）。
3. **Coordinator/Worker 模式 vs swe-eval 批跑**：本仓 swe-eval 的 `run_agent.py` 已实现多实例批跑（见 AGENTS.md §8.1 并发纪律），Orca 的 worker 模式是**桌面交互式**的同类思路；若要引入需评估与现有批跑体系的重叠。

## 六、风险与边界

- **Orca 不提供模型/推理能力**：只编排你已有的 agent 订阅；模型质量/成本仍由客户端和本仓代理决定
- **worktree 隔离不等于内存隔离**：多个 agent 并行打同一个本地后端，仍受 48GB 内存带宽与 `PROXY_MAX_CONCURRENT` 约束（Orca 不解决服务端排队）
- **批跑期禁切引擎/禁动代理**（本仓红线）对 Orca 同样适用
- 官网营销性描述多（"ship 100x"），实际收益需按任务类型验证；第三方反馈提到大仓库 worktree 创建时间与终端布局是当前局限

## 七、下载与安装（macOS，2026-12-10 核对）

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

## 八、参考
- 官网：https://orca.dev/
- GitHub：https://github.com/stablyai/orca（中文 README：`docs/readme/README.zh-CN.md`）
- 中文站：https://orca.org.cn/
- 多 agent 编排指南：https://orcapods.ai/blog/multi-agent-orchestration
- 评测聚合：https://landscape.jimmysong.io/zh/projects/orca/

---
> 本文为外部工具调研（ranking 类参考材料），非判定依据；与本仓决策冲突时以 AGENTS.md / 实际实测为准。
