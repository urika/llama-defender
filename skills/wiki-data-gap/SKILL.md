---
name: wiki-data-gap
version: 1.0.0
description: "Use this skill whenever a wiki-based query returns missing, stale, or conflicting data — i.e. the user asks 数据缺失/查不到/补录/补充数据/计算/引入新数据源, or an agent answer says 未收录/原文未披露/待补/无独立快照/数据待补. Covers the full decision tree: decide whether to recompute from existing pages, fetch an authoritative source (公告/PDF/API), or ingest a new dataset into the wiki, then persist the result so future queries can find it. Applies to fin-wiki / game_wiki / sense-making / swe-eval-wiki and the wiki-unified MCP server."
---

# Wiki 数据缺口处理（Data Gap Playbook）

当用户查询 wiki 得到「没数据 / 数据旧 / 数据冲突」时，**不要直接回答"库里没有"**，也不要随手用参数记忆补一个数字。
按下面的决策树走，并在结束后**把结果写回 wiki**——否则同一个缺口会被反复问。

## First Decision — 先判定缺口类型（必须做）

用 `wiki_search` / `wiki_context`（经 `wiki-unified` MCP）确认库里到底有什么，再选分支：

| 现象 | 类型 | 走哪个流程 |
|------|------|-----------|
| 页面存在但字段是 `null` / 待补 / 原文未披露 | **A. 字段缺失** | 流程 A |
| 库里有数据但彼此矛盾（如 1.42% vs 1.60%） | **B. 数据冲突** | 流程 B |
| 库里完全没有该对象（如某银行无快照页） | **C. 对象缺失** | 流程 C |
| 需要跨多条记录计算（均值/汇总/同比） | **D. 需计算** | 流程 D |
| 数据来自外部、库里根本没有该来源 | **E. 需引入新数据源** | 流程 E |

判定细节与避坑见 `references/gap-taxonomy.md`。

## 通用铁律（所有流程都适用）

1. **一手优先**：上市公司公告 / 监管原文 / 原始 API > 东方财富等聚合 > 参数记忆。广告软文、券商点评 ≠ 公告原文。
2. **口径先行**：区分集团/母公司、日均/法人口径、本报告期/上年同期/单季。横比前先对齐口径，见 `references/caliber-traps.md`。
3. **写回才闭环**：任何补全/计算/引入，最终必须落到一个**可被检索命中**的 wiki 页（metrics 或独立汇总页），并更新 `index.md`。只在对话里给答案 = 没解决。
4. **正文可见**：数据要写进页面**正文**（如「净息差(NIM): 1.82%」），不能只放 frontmatter——frontmatter 不进入检索片段，用户和 agent 都看不到。
5. **干净替换**：补新值前删掉同字段的旧值/占位（"待补""数据待补""均值 1.40%"），否则会出现同页矛盾。
6. **标注来源层级与核对日期**：每个新值标注 `source_tier` 与核对日期，便于日后识别陈旧数据。
7. **不编造**：原文确实没披露就填 `null` / "原文未披露"，不推算、不用同行类比填。

## 流程 A — 字段缺失（页面在、字段空）

1. `wiki_read` 该页，看 frontmatter 缺哪些字段、正文有无「待补」占位。
2. 找一手源：优先在该页已有的 `sources/` 引用里找原文路径；没有就走流程 E 获取。
3. 从原文逐字段核对，写入 frontmatter **和**正文同一行（格式参照 `references/page-format.md`）。
4. 删掉所有旧的占位/矛盾行，更新 `source_tier` 与 `*最后更新*`。
5. 跑 `python3 scripts/wiki_tool.py check`，要求 0 error。

## 流程 B — 数据冲突（同对象多个值）

1. 列出冲突值与各自来源页，判断哪个是一手、哪个是二手。
2. 以**一手原文**为准；二手值保留在「旧口径/误用」说明里，不直接删（便于审计）。
3. 在**独立汇总页**（流程 D 产物）加一行注记："旧页 X% 为二手，已按原文更正为 Y%"。
4. 修正所有引用该旧值的页面，避免"摘要说 A、正文说 B"。

## 流程 C — 对象缺失（整页没有）

1. 确认是否真缺：用代码/别名/中文名搜三次（`wiki_search` 对中英文别名敏感）。
2. 若确缺，走流程 E 获取一手源，按 `references/page-format.md` 建 metrics 页 + sources 页。
3. 在 `index.md` 登记；用 `wiki_tool.py build` 或手工更新索引统计。
4. 重启/热载 wiki 服务（fin-wiki 是 launchd `com.finwiki.wiki-qa`），验证检索命中。

## 流程 D — 需计算（跨记录汇总/同比/排名）

1. 先把参与计算的**原始记录**逐条补齐（流程 A/C），不要在缺数据的基础上算。
2. 计算写进**独立汇总页**（如 `wiki/metrics/<主题>-<期间>.md`），不是塞进某一行：
   - 表格列：对象 / 关键指标 / 数据页 wikilink
   - 顶部「口径」节写明公式、是否同口径、数据日
3. 汇总页放 `wiki/metrics/`，`source_tier` 标一手（若原始数据一手）。
4. 在 `index.md` 登记汇总页；验证 `wiki_search` 能以"主题+期间"命中它为第一名。

## 流程 E — 引入新数据源（外部原文/API）

1. **定位权威源**：交易所公告（cninfo / SSE）、公司 IR 页、监管原文、官方 API。用 `websearch` 搜 `<主体> <期间> 报告 PDF`。
   - 必须核对下载物**确为目标原文**（PDF 第一页标题/文号），别下成"延期公告""业绩说明会通知""券商点评"。
2. **下载到 raw/**：`raw/**` 按仓库约定不进 git（只留 .gitkeep），原文落这里即可；文件命名 `<日期>_<代码>_<主体>_<期间>.pdf`。
3. **抽取文本**：`python3 scripts/ingest_queue.py --extract`，缓存到 `.cache/extracted/`。
4. **建 sources 页**：`wiki/sources/<主体>-<期间>.md`，写原文路径、公告 URL、数据日、来源层级、一句话摘要。
5. **建/补 metrics 页**：逐字段核对写入（流程 A），标注"原文核对"。
6. **验证**：`wiki_tool.py check` 0 error；重启服务后 `wiki_search` 能命中新页。

> 注意：结构化数据若要进 git，放 `wiki/` 下的页面，不要放 `raw/`（被 .gitignore 忽略）。

## 收尾检查清单

- [ ] `wiki_tool.py check` → `PASS: 0 error`
- [ ] 新页在 `index.md` 登记，统计数字更新
- [ ] `wiki_search` 能以用户可能的问法命中（含中文别名）
- [ ] 前端 chat 实测：问同类问题，答案含新数据且 `sources` 指向新页
- [ ] 旧值/占位已清理，无同页矛盾
- [ ] 每个数值标了来源层级与核对日期

## 参考
- `references/gap-taxonomy.md` — 缺口判定的细节与反例
- `references/caliber-traps.md` — 常见口径陷阱（集团/母公司、日均/法人、单季/累计）
- `references/page-format.md` — metrics / sources / 汇总页的标准格式与写回示例
