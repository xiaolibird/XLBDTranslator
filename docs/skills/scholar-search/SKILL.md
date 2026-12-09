---
name: scholar-search
description: 对话式临时检索 arXiv/PubMed 学术文献（不入库、只报结果，命中自动标注是否已在本机札记库）。当用户说"搜文献/查论文/search papers/arXiv 上找/PubMed 搜/有没有关于 X 的新论文"等临时检索需求时使用。区别于月度 digest 流水线（自动筛选入库）与 scholar-notes（只查已入库札记）。
---

> 真相源：本文件在仓库 `docs/skills/scholar-search/SKILL.md`；改完须跑
> `bash scripts/install_skills.sh` 同步到 `~/.claude/skills/`。

# 临时文献检索与顶刊前沿雷达（不入库）

复用 XLBDTranslator 流水线的多源检索客户端，公开 API、无需主库密钥（`s2` 可选 `S2_API_KEY`）。
命中结果会对照 `literature_index.json` 自动标注「📚 已在札记库（citekey）」，若库内已标撤稿则额外标出 `⛔ 已撤稿`。

## 用法

```bash
cd /Users/xiaolibird/Documents/GitHub/XLBDTranslator-dev
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/search_pubs.py "<检索式>" [选项]
```

选项：
- `--source {arxiv,pubmed,europepmc,preprints,openalex,s2,all,multi}`：默认 `all`（arXiv + PubMed，不去重）；`multi` = arXiv + PubMed + EuropePMC + OpenAlex（默认自动去重）；`preprints` = EuropePMC 预印本（medRxiv / bioRxiv，`SRC:PPR`）；`s2` = Semantic Scholar
- `--max N`：每源最大条数，默认 15，**上限 100**（超过会被收敛到 100；PubMed 走 GET 拼 PMID，护栏防 URL 过长）
- `--days N`：只要最近 N 天；**或** `--from YYYY-MM-DD --to YYYY-MM-DD` 历史区间。两者**互斥**，`--from`/`--to` 必须成对出现
- `--sort {date,relevance,cited}`：排序方式（默认 `date`；`relevance` / `cited` 在支持的源如 OpenAlex / EuropePMC 生效）
- `--min-citations N`：最低被引数过滤（OpenAlex / S2）
- `--oa-only`：仅开放获取文献（OpenAlex）
- `--dedup`：多源结果合并去重（`--source multi` 默认开启，`--source all` 需显式加 `--dedup`）
- `--snowball ID` / `--direction {refs,cites,both}`：按 DOI / arXiv / PMID / OpenAlex ID 做引文滚雪球检索（OpenAlex 主路 + S2 回退；`refs` 参考文献、`cites` 施引文献、`both` 双向，可省略 `query`）
- `--profile PROFILE` / `--expand-profile`：指定研究方向 profile 名（`config/profiles/<name>.yaml`）；加 `--expand-profile` 按该 profile 的 `search_queries` 自动展开多源检索（可省略 `query`）
- `--abstract`：打印完整摘要（默认截 240 字符）
- `--json`：结构化输出 `{"results": [...], "failures": [...]}`。`results[]` 含 `published`（`YYYY-MM-DD`）、`in_library`、`in_library_retracted`（bool）、`citation_count`、`relation`（滚雪球时为 `reference`/`citation`）；`failures` 含失败源标签（`arXiv` / `PubMed` / `EuropePMC` / `Preprints` / `OpenAlex` / `S2`），非空表示结果**可能不完整**（退出码仍为 0，务必检查）

退出码 / 失败区分（重要）：
- 有结果或"真的没命中"→ 退出 0（无命中时打印 `没有命中。`）。
- 请求的**全部源检索失败**（网络/代理/限流）→ 退出码 **2**，stderr 打印失败原因；
  这不是空结果，别向用户汇报成"没有相关论文"。
- 部分源失败（如 arXiv 挂了但 PubMed 有结果）→ 退出 0；文本模式结尾行标注哪个源被跳过，
  `--json` 模式则看 `failures` 字段（退出码不体现部分失败）。

## 检索式与排序（arXiv/PubMed 需收紧检索式；OpenAlex/multi 可用 --sort）

arXiv 与 PubMed 默认按发表日期降序，检索式松了容易混进弱相关新文；需要按相关度或高被引筛选时，可切到 `--source openalex` / `--source multi` 并配合 `--sort relevance|cited`、`--min-citations`、`--oa-only`。

- **arXiv**：用字段语法收紧。`ti:"graph transformer"`、`abs:"missing not at random"`、
  `cat:cs.LG AND all:"EHR"`。裸词组默认全字段 AND，容易漂。
- **PubMed**：短语加引号 + 字段标签。`"missing not at random"[tiab]`、
  `("MNAR"[tiab] OR "informative missingness"[tiab]) AND "electronic health records"[tiab]`。
  裸词会被 NCBI 自动 term mapping 扩得很宽。
- 用户给的是自然语言主题时，**你负责把它改写成上述紧检索式**再跑；
  首跑结果弱相关时主动收紧重试一次，不要把噪音直接呈给用户。

### 自然语言 → 紧检索式（照做示例）

1. 用户："有没有电子病历里缺失数据不是随机缺失（MNAR）的插补新方法"
   - PubMed：`("missing not at random"[tiab] OR "MNAR"[tiab]) AND ("imputation"[tiab] OR "missing data"[tiab]) AND ("electronic health record*"[tiab] OR "EHR"[tiab])`
   - arXiv：`abs:"missing not at random" AND (abs:imputation OR abs:"missing data") AND cat:stat.ME`
   - 跑：`... --source multi --dedup --max 15`

2. 用户："图 transformer 做分子性质预测的最新工作"
   - arXiv（此题偏 CS/ML，PubMed 命中少）：`ti:"graph transformer" AND abs:"molecular propert*"`，或放宽 `abs:"graph transformer" AND abs:molecul*`
   - 跑：`'ti:"graph transformer" AND abs:molecul*' --source arxiv --days 180`
   - 若 <3 条，去掉 `ti:` 限定改 `abs:` 再跑一次。

3. 引文滚雪球（追溯关键文献上下游）：
   - 跑：`--snowball 10.1056/NEJMoa1200303 --direction both --max 20 --json`

## 跨源去重与撤稿标记

`--source multi` 与 `--snowball` 会自动调用 `deduplicate_items` 合并去重；`--source all` 默认不去重（多个源同时成功时结尾行标注「未去重」），加 `--dedup` 即合并去重。要自行在呈现层二次合并时规则如下：

- **首选按归一化 DOI 合并**：把 DOI 小写、去 `https://doi.org/`、去尾标点后比较（脚本内部
  `_in_library` 同一套规则）。两条 DOI 相同即同一篇，保留信息更全的一条（通常 PubMed 有期刊/
  PMID，arXiv 有 `arxiv_id` 与预印本链接——可合并两边的 id 一并呈现）。
- DOI 都缺时退而用 `arxiv_id`（去 `vN` 版本后缀）比较，再退到标题（小写、非字母数字折空格；
  纯 CJK 标题归一为空串、不可比，此时不合并）。
- **📚 与 `⛔ 已撤稿` 标注**：匹配键同上面三级回退（DOI → `arxiv_id` → 归一化标题）。
  若命中的库内条目已标撤稿（`retracted` 或 `status == "RETRACTED"`），文本模式打印
  `📚 已在札记库（<citekey> ⛔ 已撤稿）`，`--json` 为 `"in_library_retracted": true`。
  看到 `⛔ 已撤稿` 必须在汇报中明确提醒，不可当作有效支撑文献推荐。

## 顶刊前沿热点雷达（frontier_radar.py）

要浏览**四大医学顶刊（NEJM / The Lancet / JAMA / BMJ）及核心子刊 / ICU 刊群 / JCR Medical Informatics Top 20（`med_informatics_top20`）**近期热点概念与增速趋势（定义见 `config/journal_watch.yaml`），使用 `scripts/frontier_radar.py`（只读分析，不产出入库候选；单刊全量筛选走 `screen-journal`）。每周滚动 `digest` 默认在 Step 2.3 自动运行（覆盖 `big4_flagship` + `big4_ai_digital` + `big4_sisters` + `med_informatics_top20`），独立落盘 `output/scholar_digest/frontier_radar_YYYY-MM-DD.{md,json}` 并把 Top 8 概念嵌入本周 digest Markdown，历史 `--month`/`--since` 回填自动跳过（可用 `--no-frontier-radar` / `--frontier-groups` 控制）：

```bash
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/frontier_radar.py --list
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/frontier_radar.py --group big4_flagship --days 90
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/frontier_radar.py --group big4_flagship --group med_informatics_top20 --days 30
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/frontier_radar.py --all-groups --days 60 --baseline-days 180 --source openalex --exclude-commentary --summarize --profile <name> --json --out output/frontier_radar.json
```

常用参数：
- `--list`：列出 `config/journal_watch.yaml` 里的刊群与期刊后退出
- `--group GROUP`：选择关注刊群（可重复或逗号分隔，默认 `big4_flagship`）；`--all-groups` 纳入全部配置刊群
- `--days N`：最近前沿窗口天数（默认 90）；`--baseline-days N`：可选基线比较窗口（接在当前窗口前，>0 时计算概念增速）
- `--source {pubmed,openalex}`：`pubmed`（默认，带 MeSH）或 `openalex`（带概念与被引）
- `--exclude-commentary`：排除社论/来信/评论，只统计原创研究与综述
- `--summarize`：调用 LLM 生成前沿简报解读（可配 `--profile <name>` 对照研究主线）
- `--json` / `--out PATH`：输出机器可读 JSON 或把 Markdown/JSON 简报落盘到指定路径

## 汇报格式

给用户：每条 标题（+📚 已收录标记）/ 来源+日期+期刊 / DOI 或 arXiv id / 链接 /
一句话摘要要点；结尾说明命中数。用户想深入某篇时的衔接：
- 「精读这篇」→ 让用户提供 PDF（或 OA 可得时先下载）走 `read-paper` skill；
- 「札记库里有没有相关的」→ 走 `scholar-notes` skill。

判断"库里是否已有类似文献"（比自动的 📚 标注更模糊的相似判断）用语义检索。
**照抄这条命令**（XLBDTranslator-dev 仓库根目录跑，语义命中不要求原文用词一致）：

```bash
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 \
  scripts/notes_search.py "<标题或摘要句>" --level paper --mode dense --min-score 0.62 --limit 5 --json
```

⚠️ **`--mode dense --min-score 0.62` 两个参数都不能省**，原因是默认模式有个会坑人的性质：
默认 `hybrid` 按 RRF **融合名次**排序（2026-08-29 起默认再经 bge-reranker 重排），
**两者都不是按余弦分数排序**，所以 `--limit N` 截出来的前 N 条
里可能根本没有分最高的那条（实测：某查询全库唯一一条 ≥0.62 的命中排在 hybrid 第 12 位，
`--limit 5` 完全看不到它，照着下结论就会漏报库内强近邻）。`--mode dense` 才按分数降序，
`--min-score` 直接施加阈值、把判据交给脚本而不是靠眼睛看列表。

**两轮用法（推荐）**：先 `--mode dense` 看分数判强弱，若无输出再跑一次 `--mode hybrid`
补召回——实测两种模式的失败集**完全不相交**（75-case bench 上两者都丢出 top-10 的 = 0 条，
并集 @10 = 75/75，而单跑最好的模式只有 70/75）。dense 强在概念换述、hybrid 强在纯关键词
与中文词面命中，任何一个单跑都会漏掉另一个的主场。（2026-08-29 起第二轮 hybrid 的输出
顺序是 reranker 序而非 RRF 序，但重排不改集合成员，本段的并集召回结论不受影响；
hybrid 轮只用来补「有没有」，不要读它的排序位次判分数强弱。）

（2026-08-23 更新：`--min-score` 在 `hybrid` 下**已经能真正过滤**了——此前它只约束 dense
泳道，BM25 单路命中无门槛地占 `--limit` 名额，导致门槛越高结果越脏；离题探针配
`--min-score 0.95` 曾能返回 108 篇。**但排序仍不是分数序**——hybrid 按 RRF 名次排序、
且 2026-08-29 起默认再经 bge-reranker 重排（头行标「已重排」，JSON 有
reranked/rerank_score；rerank 分与 0.62 等任何门槛不可比），所以上面 `--mode dense`
这条建议一个字都不能省：要按分数看排名，只有 dense（dense 默认不重排）。）
`--level paper` 默认走瘦+厚双路：既比标题+一句话判词，也比库内回填的原文摘要——
每条结果的 `match_source` 标注命中来自 `title` 还是 `abstract`（摘要命中判"疑似同篇"更可信）。

`--json` 输出结构：顶层 `{total, shown, truncated, query, mode, reranked, results}`，
`results[]` 每条含 `citekey / score / score_kind / rerank_score(仅重排时出现，交叉编码器
logit，只用于排序，与 score/0.62 门槛不可比) / score_from / match_level / match_source /
year / title / one_line / hits / note_file / note_line`。推荐命令走 `--mode dense`，
正常应见 `reranked: false`。
**`score_from` 必看**：它说明 `score` 取自篇级（`"paper"`）还是句级（`"highlight"`）。
下面「≥0.62 判库内疑似同篇」那条判据**只对 `score_from == "paper"` 成立**——句级 0.71
只说明"库里有一句相关证据"，不等于"库里已有这篇"。`match_source` 回答的是另一个问题
（这篇有没有句级命中），两者不能互相替代。

**怎么读语义命中（勿误报）**：
- 语义命中 ≠ 已收录——📚（索引精确匹配）才是收录判据，notes_search 只说明库里有**近邻**；
- **命中数本身没有意义**（不加 `--min-score` 时门槛 0.4 极宽，随便一个查询都有几百条），
  只看分；上面那条命令已经把 0.4~0.62 的主题相关噪声滤掉了，**有输出才提，没输出就是没有**；
- 分数怎么读：≥0.62 **且 `score_from == "paper"`** 才值得向用户提示「库内疑似同篇/强近邻」
  （0.62 是 digest 近邻注入的标定线，本链路属**借用**、query 形状与那次标定不完全一致，
  见 thresholds.py 的记账）；
  **≥0.78 且 citekey 与某条结果的 📚 标注一致，多半是这篇自己**（已收录论文会自命中
  ~0.8），那不是"新发现的近邻"，先回头看该条有没有 📚；
- 句级证据检索是另一套 0.55 口径；三条链路阈值集中在仓库 `src/scholar/thresholds.py`。

## 边界

- 本 skill **不写库**：不动 seen、不进索引、不触发筛选/翻译流水线。
- Gmail（Scholar Alert 邮件）不在本 skill 范围——那是月度流水线的输入源；
  临时查邮件用会话里的 Gmail 连接器。
- 检索失败常见原因：代理把 IPv6 黑洞（客户端已强制 IPv4 规避）；NCBI 限流（脚本已带礼貌间隔）。
