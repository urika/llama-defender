# 页面格式与写回示例

## metrics 页（单对象数据快照）

```markdown
---
type: metric
metric: 财务报表核心指标
period: 2026Q3
asof: 2026-09-30
unit: 亿元
source: 三季报原文（raw/filings/，见一手来源）
source_tier: 一手
notice_date: 2026-10-29
revenue: 1626
net_profit_attributable: 553
nim: 1.60  # 2026Q3 原文核对
npl_ratio: 1.15  # 2026Q3 原文核对
coverage_ratio: 201.94  # 2026Q3 原文核对
---

# 中信银行 601998.SH 2026Q3 数据快照

## 口径: CAS；货币: 人民币

### 2026年前三季度
- 净息差(NIM): 1.60%｜不良贷款率: 1.15%｜拨备覆盖率: 201.94%（2026Q3 原文核对）
- 营收: 1,626 亿（同比 +3.3%）
- 归母净利: 553 亿（同比 +3.6%）

### 一手来源（2026-12-06 入库）
- [[sources/中信银行-2026年第三季度报告]]：原文 `raw/filings/2026-10-31_601998_中信银行_2026Q3.pdf`

*最后更新: 2026-12-06*
```

要点：
- **正文那一行是用户/检索唯一能看到的数据**（frontmatter 不进检索片段）。
- 数值统一两位小数（1.60 而非 1.6）。
- 删掉旧占位行（"不良率/拨备: 数据待补"）和矛盾行（"拨备覆盖率: 203.6%"）。
- 来源从二手改一手后，把正文里引用二手基准的句子也改掉（如"高于股份行均值 1.40%、光大 1.42%、浦发 1.43%"）。

## sources 页（一手资料）

```markdown
---
type: source
title: 中信银行2026年第三季度报告
source_tier: 一手
asof: 2026-09-30
ingested: 2026-12-06
---

# 中信银行2026年第三季度报告

## 元信息
- 原文路径: `raw/filings/2026-10-31_601998_中信银行_2026Q3.pdf`
- 公告 URL: https://static.cninfo.com.cn/finalpage/2026-10-30/1225645558.PDF
- 抽取文本: `.cache/extracted/...txt`

## 一句话摘要
中信银行 2026 年前三季度营收 1,626 亿、归母净利 553 亿。

## 关键要点
- 净息差 / 净利息收益率: 1.60%
- 不良贷款率: 1.15%
- 拨备覆盖率: 201.94%

## 对本库的影响
为 metrics 页提供一手来源。

*最后更新: 2026-12-06*
```

注意小节用 `##` 二级标题（`wiki_tool.py check` 强制要求「关键要点」等小节）。

## 独立汇总页（跨对象对比）

```markdown
---
type: metric
metric: 净息差(NIM)/不良率/拨备覆盖率横比
period: 2026Q3
asof: 2026-09-30
source_tier: 一手
aliases: [银行NIM对比, 股份行净息差]
---

# 上市银行净息差 NIM 横比（2026Q3）

## 口径
- NIM = 净息差/净利息收益率（日均口径）；未披露填「原文未披露」，不推算。
- 口径陷阱：法人 vs 日均不可直接横比。

## 数据：全国性股份行（9 家）
| 银行 | 代码 | NIM | 不良率 | 拨备覆盖率 | 数据页 |
|---|---|---|---|---|---|
| 招商银行 | 600036 | **1.82%** | 0.94% | 389.39% | [[metrics/招商银行-600036.SH-2026Q3]] |
| 浦发银行 | 600000 | 原文未披露 | 1.24% | 195.66% | [[metrics/浦发银行-600000.SH-2026Q3]] |

## 相关页面
- [[concepts/净息差与银行收入结构]]

*最后更新: 2026-12-06*
```

汇总页命名 `<主题>-<期间>.md` 放 `wiki/metrics/`，并配 aliases 方便中文问法命中。

## 写回命令序列

```bash
cd ~/APP/mem_sys/fin-wiki
python3 scripts/ingest_queue.py --extract          # 抽取新 PDF
# 编辑/新建 wiki/sources/*.md 与 wiki/metrics/*.md
python3 scripts/wiki_tool.py check                  # 必须 PASS 0 error
# 更新 index.md（统计数字 + 新页登记）
launchctl unload ~/Library/LaunchAgents/com.finwiki.wiki-qa.plist
launchctl load ~/Library/LaunchAgents/com.finwiki.wiki-qa.plist
git add <wiki 文件> && git commit -m "..."         # raw/ 不进 git
```
