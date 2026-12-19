# 科研札记文献库 · Agent 使用说明

> 本文件由 XLBDTranslator-dev 的 `scripts/notes_index.py` 自动部署(源文件在仓库 `docs/agents/scholar_notes_AGENTS.md`,勿直接改这份副本)。
> 面向对象:在**任何项目**(尤其论文写作项目)中工作、需要检索/引用文献的 Claude agent。

本目录是一个按周入库、按月回填的文献库:Gmail Scholar 提醒 + PubMed + arXiv → LLM 方法学三态筛选 → 优先级排序 → top-5 强模型**全文精读**(句级角色标记 可引用证据/可反驳观点/方法论借鉴,聚合成 `highlights[]` 供工作流按用途调取,关联研究主线 MNAR / MA-GCT / EHR 缺失机制)。

## 目录结构

| 文件 | 内容 |
|---|---|
| `literature_index.json` | **机器可读总索引**(先查这个,再读原文) |
| `INDEX.md` | 人读索引(统计 + 按月表格) |
| `all_references.json` | **全局书目**(全库去重合并的 CSL-JSON,pandoc 直接挂;自动刷新,勿手改。只含 `duplicate_of==null` 的键——渲染月度 md 本身请仍用同月 references.json) |
| `科研札记_<标签>_全文精读.md` | **自动**札记(`series:"auto"`):Gmail/检索 → 三态筛选 → top-5 全文精读。标签 = `YYYY-MM[-DD][-批次名]`(含 `YYYY-MM-主题`,如 2026-08-npjDM);其中 `YYYY-MM-DD`
(周一日期)是周度 `ingest_notes.py` 的产物,2026-09 起的主力产线 |
| `科研札记_<标签>_手动精读.md` | **手动**深度精读(`series:"manual"`):人给 PDF,agent 亲读整本 + 脚本交叉核验,通读更彻底。标签同上,多为 `YYYY-MM-DD-批次名` 或 `YYYY-MM-主题` |
| `科研札记_YYYY-MM-DD-<BookSlug>_书籍精读.md` | **书籍**按章精读(`series:"book"`):整本教科书/工具书按目录切章 → 对研究问题分诊 → 只深读值得读的章 → 逐字引句 grep 回原文回验。句级证据带原书页码锚,引用须用定位符 `[@key, p. N]` |
| `科研札记_<标签>_{全文,手动}精读.references.json` | 该札记 CSL-JSON 参考文献(pandoc 可直接用) |
| `科研札记_<标签>_{全文,手动}精读.index.json` | 该札记结构化 sidecar(索引数据源,一般不用直接读;老 auto 月没有) |
| `科研札记_<标签>_{全文,手动}精读.docx` | 样式化 Word 版(人读,agent 勿解析) |
| `manual/<标签>/*.paper.json` | 手动精读的中间 bundle(内部用,勿检索) |
| `books/<BookSlug>/` | 书籍精读的工作区(`book.manifest.json` 书目+目录+页偏移+分诊矩阵、`chNN.chapter.json` 章 bundle、`triage.md` 热力图;内部用,勿检索) |
| `topics/<slug>.md` | **概念页**(按概念横切全库的活综述,见下) |
| `topics/INDEX.md` | 概念页目录 |
| `topics/weekly/<周一>.md` | **每周人读增量摘要**(只看本周哪些概念页变了、变了什么、哪里要复核;导航层,不是新证据) |
| `topics/weekly/INDEX.md` | 周度增量摘要目录 |

## 常用 CLI 命令总览(在仓库根加 `PYTHONPATH=.` 运行)

| 脚本 | 职责 | 关键子命令与常用参数 |
|---|---|---|
| `scripts/notes_search.py` | 语义 + BM25（英文词 + CJK 2-gram + 缩写 + citekey 泳道）混合检索 | `--role` `--series` `--book` `--year-from` `--year-to` `--venue` `--tag` `--project` `--status` `--include-muted` `--include-archived` `--mode hybrid\|dense\|sparse` `--rerank` / `--no-rerank` `--rerank-pool N` `--cite` `--evidence-only` `--json` |
| `scripts/notes_query.py` | 精确子串 AND 匹配（role 硬门槛用它） | `--role citable\|refutable\|method` `--tier` `--month` `--series` `--book` `--cite` `--json` |
| `scripts/manage_library.py` | 馆藏策展元数据与健康体检（不改写原札记 md） | `stats` `health` `check-cites`（撤稿/缺失退 `1`） `list` `status --set active\|muted\|archived`（与 `RETRACTED` 严格隔离）`tag --add\|--remove` `project` `note` `export-bib` |
| `scripts/manage_profile.py` | 多研究方向 profile 管理（`config/profiles/*.yaml`） | `list` `show [name]` `use <name>` `create <name> [--standalone] [--from BASE]` `validate [name]` `diff <name>` |
| `scripts/search_pubs.py` | 临时多源检索与引文滚雪球（不入库，命中库内撤稿标 `⛔ 已撤稿`） | `--source arxiv\|pubmed\|europepmc\|preprints\|openalex\|s2\|all\|multi` `--sort date\|relevance\|cited` `--min-citations` `--oa-only` `--dedup` `--snowball ID --direction refs\|cites\|both` `--profile` `--expand-profile` `--json` |
| `scripts/frontier_radar.py` | 四大医学顶刊（NEJM / Lancet / JAMA / BMJ）及子刊前沿概念雷达 | `--list` `--group` `--all-groups` `--days` `--baseline-days` `--source pubmed\|openalex` `--exclude-commentary` `--summarize` `--profile` `--json` `--out` |
| `scripts/screen_journal.py` | 单期刊 PubMed 检索 + 预筛 + filter-v3 批量裁决（产物按 `search_results_<slug>.json` 隔离） | `--stage search\|filter\|all` `--from` `--to` `--no-prefilter` `--exclude-non-research` `--no-llm` `--profile` |
| `scripts/build_topics.py` | 概念页合成与自检 | `--profile` `--topics-config` `--topic` `--affected-by` `--affected-by-note` `--verify` `--audit` `--dry-run` |
| `scripts/ask_notes.py` | 问答归档到 `topics/qa/`（混合证据 + 论文标题接地） | `--profile` `-q` `--role` `--min-sim` `--audit` `--strict` `--verify`（`QAAudit.bare_cites` + 排除撤稿/撞键）`--reask` `--reask-all --yes` |
| `scripts/read_pdf.py` | 手动 PDF 深度精读（出口带 `verify_citable_numbers` 防线） | `ingest [--profile] [--month] [--title]` / `finalize` / `regen` |
| `scripts/book_digest.py` | 整本书按章精读（`book_triage` 解析失败 `selected=True`，`quote_verify` 支持跨页） | `manifest` / `questions` / `triage --apply` / `read --apply` / `verify`（未达 `--min-rate` 退出码 `1` 硬门禁）/ `finalize` / `status` |
| `scripts/lint_notes.py` | 知识层体检（撤稿/对撞/陈旧/覆盖缺口/派生物新鲜度） | `--skip-contradictions` `--offline` `--dry-run` `--vault-dir` |
| `scripts/notes_index.py` & `scripts/notes_embed.py` | 刷新索引与全库/合成向量同步 | `--full` `--fix-collisions` `--fix-inline-citekeys`；`notes_embed.py --synthesis` |
| `scripts/rag_bench.py` | 检索质量基准回归 | `--suite` `--batch` `--mode` `--rerank` `--rerank-pool` `--paper-lanes` `--json` |

## 概念页(topics/)——按概念找答案,不是按论文

上面所有文件都是 **paper-centric** 的:回答「某篇论文说了什么」。`topics/` 是另一个轴,
**concept-centric**:回答「关于某个概念,全库现在的共识、分歧与缺口是什么」。

问题形如「MNAR 诊断都有哪些方法、各自前提是什么」「跨中心迁移的证据怎么说」时,
**先读概念页再决定要不要下钻到单篇**——它已经把几十篇里的相关句子合成好了,比你自己
跑一轮检索再逐篇读快得多。

- 每条论断后面的 `[@citekey]` 均由**证据编号回译**产生(LLM 只能引用召回集合里的编号,
  越界即剔除;模型自己写出的引用标记——不论带不带方括号——也会被剥离并计入
  `stripped_cites`),citekey 因此不是模型现编的,而是来自召回集合。`scripts/build_topics.py
  --verify` 会扫描死键(索引里已不存在的旧 citekey)与残留裸引用(`bare_cites`)兜底,`--audit`
  可复查转述与接地审计状态;看到 ⚠️ 再去核实即可,没有异常时不必逐条复核;
- 页面底部「本页证据」列出全部召回证据及其 `note_file:note_line`,要核验哪句话出自哪里
  照着点进去即可;标 ○ 的是召回了但没被用上的;
- 「⚔️ 分歧与冲突」一节是**有意保留的矛盾**,不是编辑疏漏——写 critique / discussion 时
  这里是现成的靶子;
- frontmatter 的 `n_evidence` / `n_papers` 是这一页的证据基础厚度;`invalid_refs` 若明显
  大于 0 说明那一轮合成质量可疑,读时留个心。

### 每周只想看人读增量：`topics/weekly/`

概念页正文为了完整性通常有几十条论断，不适合每周通读。周度 `ingest_notes.py` 入库并完成
受影响页重合成后，会自动生成 `topics/weekly/<周一 YYYY-MM-DD>.md`；月度回填和手动精读
不生成这份周报。Obsidian 中对应 `02-主题/每周增量/`。

读法是：先看「本周速览」→ 按页看 2–4 条实质变化 → 有 ⚠️ 的页优先回查 → 需要完整语境时
点进原概念页。摘要是**本周累计视图**：以本周第一次运行前的**生成块正文**为基线，同周后来
的入库继续与同一基线比较，所以第二次运行不会把第一次的变化挤出报告，也不会重复调用模型；
覆盖说明时间戳与证据表编号重排不算实质变化。没有变化时不调用 LLM；同周已有报告也不会被
后来的空跑覆盖。模型综合不可用时会标 `degraded: true`，改用原样抽取的新版新增/改写条目，
不把降级文字冒充综合结论。

基线、本周累计触发论文键、失败/缺失记录与质检细节缓存记在 `topics/weekly/<周一>.state.json`（机器状态，不要
手改）。删掉它不会丢历史：下一次运行会把当时的周报正文迁进「本周更早的更新」，但从那一
刻起只能以当前正文为新基线，早先变化的「新增/改写」细节无法再重新综合。页面中途回退到
周初基线时，此前报告里该页的描述同样移进「本周更早的更新」，报告主体始终反映现状。

周报只是**导航层**：程序会把数字未接地及首个未接地位置、非法引用、单一来源比例、失败/
冲突页写进去——生成块被手改（哨兵校验不过）或页面被删的页不参与变化比较，只列进「未完成
更新」请人工处理；但它不新增证据，也不证明其余转述已人工核验。具体数字与写稿引用仍须回到
概念页证据表。周报与概念页一样有「我的批注」区，重跑保留批注；生成块不要手改。

**覆盖说明与证据不足(2026-10-13 起,概念页与问答页同构)**:

- 每页顶部有一块「**本页覆盖范围**」(引用块,确定性生成、不经 LLM):库是按研究画像筛选的
  方法学库(篇数、来源、月份范围现算自索引),**只有有句级精读的那部分(约 40%)能进证据表**,
  有多少篇没读到全文,本页证据来自几篇独立来源、其中几篇只读到摘要,以及固定一句
  **库里没有 ≠ 文献里没有**(要确认「领域里有没有人做过」用 `scholar-search`,追引用链须
  Semantic Scholar + OpenAlex 双路)。最后一行说明筛选配置是否通过召回认证(2026-11-30 起
  build_topics/ask_notes 已把当前筛选指纹传进来:认证记录里存有**当前指纹**的通过记录才显示
  已认证;文件不存在、指纹对不上都显示「尚未经召回认证」)。
- **独立来源**:证据的 citekey 解析到 keeper(预印本与正式版合并后算一篇),撤稿不计,
  不按作者组合并(同一课题组的系列论文仍算多篇,会高估独立性)。
- **证据不足不硬写**:概念页(固定判据:相似度 ≥ 0.55 的独立来源 < 3)与问答页(分布判据:
  按该问题自己的全库相似度分布定动态阈值,独立来源 < 2)不足时**不调 LLM**,落一页
  「库内证据不足」存根——列出召回到的证据原句、判定依据的数字(阈值、来源数、最高分,方便判断
  是不是误拒)和下一步。存根页本身是一个有效答案(问过了,库里不够),问答存根下次查重能命中。
  认为是误拒:`build_topics.py --topic <slug> --force-synthesize` /
  `ask_notes.py "<问题>" --force-synthesize`,页面会标注「证据不足时被强制生成」。
  **已知局限**:相邻但画像外的问题(如影像分割数据增强)库里有真实的方法学近邻,相似度分不开,
  闸门拦不住——这类靠覆盖说明让人判断。阈值标定见 `src/scholar/thresholds.py` 注释。
- **单一来源**:论断行末的 `［单一来源］` 表示它只挂了一个独立来源(强度轴);问答页还会在
  依据合计不足 2 篇时于 answer 前加「库内证据不足」提示。它与 ask_notes v3 的 ❌/❔ 审计标记
  是**两个不同的轴**(强度 vs 转述忠实度),不要合成一个分数。
- 新 frontmatter 键(受管,v1/v3 旧页没有也照常读取):`coverage_pool_papers`、
  `coverage_title_only`、`n_independent_sources`(闸门口径:概念页=召回后达标来源数,问答=
  全库扫描达标来源数)、`abstract_level_papers`、`single_source_claims`、
  `evidence_status`(`ok`/`insufficient`/`forced`)、`filter_certified`、`synth_provider`、
  `synth_model`、`synth_model_verified`(取不到应答者时为 false,`synth_model` 记请求值)、
  问答页另有 `audit_model`。`topic_schema` 升到 2、`qa_schema` 升到 4。
- 倒退保护:已有的非存根页以前达标、这次却不足,多半是向量库或阈值故障,不会被存根覆盖
  (返回失败并提示;确认无误加 `--force-synthesize` 或删页重建)。

**怎么读引用率(○/● 与 `evidence_used`)**:这个比例**不能单独当质量信号**。
低不一定是 `queries` 跑偏——也可能是证据池混进了「对我研究的联想」这类精读者主观批注
(2026-08-16 起默认从召回排除,见 `config/topics.yaml` 的 `exclude_sections`,但某页可能
显式覆盖了默认值);高也不代表论断都扎实——曾实测某页 98% 引用率里近三分之一是与核心
问题无关的「方法联想」杂谈被顺带引用"注水"出来的。判断某一页可不可信,看具体论断是否
带条件/数据集/效应量、「⚔️ 分歧与冲突」两侧是否确实来自不同文献,比看这两个比例数字可靠。

**已知局限:要把具体数字写进稿子,先点开证据表核对原句**。防线保证的是「citekey 与原句
真实存在」(编号回译 + `--verify`),**不保证转述没有失真**——从证据到论断这一步由 LLM 完成,
靠 prompt 铁律约束,不是程序强制。实测过的失真样式:同一组并列数字里最不利的那个被静默
丢掉(四个值 66.0/4.4/70.2/64.4 被写成范围「64.4–70.2」,真实范围 4.4–70.2,差 16 倍),
且**同一页的正文小节写对了、分歧区仍然写错**。所以:结论性判断可以直接读页面,
**具体效应量/百分比一律回证据表看原句**,尤其是「⚔️ 分歧与冲突」里的数字(那里最容易被
直接摘去写作,也最容易因为丢掉不利数字而让某一方显得更强)。

概念页由 `scripts/build_topics.py` 从 `config/topics.yaml` 定义的主题生成,新论文入库后
重跑即更新(周度/月度/手动 PDF 三条入库路径都会自动只重合成受影响的页;一页若连续多轮
没被新论文命中,超过 `--stale-after-days`(默认 30 天)也会被强制重合成一次兜底,不必
苦等"恰好有新论文挤进证据集")。**它是派生物**:内容全部来自 `highlights[]`,不构成
独立事实来源;有疑问时以月度札记原文为准。

⚠️ **撤稿论文的处置（2026-08-17 起改口径）**:**保留札记**——读过它、判断过它的记录
不该消失,删掉等于假装没读过。只做三件事:

```bash
# 1. 在该条的「裁决」行末尾加标记(md 是唯一真相源,跟着札记进 git)
#    **裁决**: `MAYBE` · conf 0.30 · ⚑ RETRACTED
# 2. 刷新索引(解析出 flags,并把它从 all_references.json 剔除)
PYTHONPATH=. python scripts/notes_index.py
# 3. 同步向量库(整篇踢出 RAG,概念页/问答/notes_search 从此都召不到它)
PYTHONPATH=. python scripts/notes_embed.py
```

标记之后:札记原样留着、`literature_index.json` 里 `flags: ["RETRACTED"]`、
**不在向量库、不在全局书目**。有人手打 citekey 想引它,pandoc 会渲染成 `(key?)` 当场炸
——这正是想要的失败方式。`scripts/lint_notes.py` 认得出"已标记",不再每月报警;
只有**查出来但还没标记**的才是 🚨 硬信号(退出码 1)。

若它曾是某概念页的证据来源,标记后要重跑那几页:
```bash
grep -lF '[@<被撤稿的 citekey>]' output/scholar_notes/topics/*.md
PYTHONPATH=. python scripts/build_topics.py --topic <上一步列出的 slug>...
```
用 `--topic`(强制重合成)而不是 `--affected-by <该 citekey>`——后者判的是"这个 citekey
有没有挤进证据集",而它已经不在向量库里了,必然查无此键、永远判"不受影响"。

**撤稿现在会自己找上门,不必等你想起来查**:月度回填收尾会跑一遍知识层 lint,
撤稿命中时弹系统通知(标题「Scholar 库里有撤稿论文」)并在报告里点名"它正在给哪几页
概念页当地基"。见下一节。

## 知识层 lint(`topics/_lint.md`)——整个库摆在一起看有没有问题

`build_topics.py --verify` 问的是**格式**:这一页的每个引用还追得回去吗。
`scripts/lint_notes.py` 问的是另一类问题:**把整个库摆在一起看,知识本身有没有问题**。
产物是 `topics/_lint.md`(同步到 vault `02-主题/_lint.md`,citekey 转 wiki 链接可直接点开)。

```bash
PYTHONPATH=. python scripts/lint_notes.py                     # 四项全跑(对撞要调 LLM,约 8 分钟)
PYTHONPATH=. python scripts/lint_notes.py --skip-contradictions  # 只跑不花钱的三项(月度自动跑的形状)
# 「派生物新鲜度」子项默认随跑(向量库/vault/时间线xlsx/书目/备份快照 vs 索引;--skip-freshness 跳过)
PYTHONPATH=. python scripts/lint_notes.py --offline --skip-stale --skip-coverage  # 只补跑对撞
PYTHONPATH=. python scripts/lint_notes.py --offline --dry-run    # 什么都不调用,只看候选统计
PYTHONPATH=. python scripts/lint_notes.py --vault-dir ~/Documents/ScholarVault  # 显式指定 vault(见下「ack 写在哪」)
```

四项检查:

1. **☣️ 撤稿**(唯一联网项,~20 秒):全库 DOI 过一遍 OpenAlex 的 `is_retracted`,
   外加"标题以 RETRACTED/WITHDRAWN/撤稿/已撤回 开头"这个独立的第二信号(OpenAlex 的
   结构化撤稿记录有已知覆盖缺口)。**读结论前先读它上面那行分母**——本库相当一部分 keeper
   压根没有 DOI(2026-08 实测 2256 篇里 358 篇;回填会补 DOI,这个数字随入库变化),"0 篇撤稿"从来不等于
   "库是干净的"。命中且尚未在札记里打 ⚑ RETRACTED 标记时 CLI 退出码 1,
   **且这个 1 优先于报告落盘冲突的 2**(发现绝不能因为报告写不进磁盘而丢失)。
   命中的每一条会**分别**列出「已被概念页引用:X、Y」与「已被问答页引用:X、Y」
   (2026-09-17 起新增后者)——概念页引用意味着"这几页的论断可能建立在被撤销的
   结论上,标记后必须重跑这几页";问答页不会自动重合成,正确动作是重问
   (`ask_notes.py --reask <slug>`,报告里直接给可粘贴的命令)。两者都没有才会写
   "未被任何概念页或问答页引用"。
2. **⚔️ 跨文献对撞**(唯一调 LLM 的一项):全库 `citable ↔ refutable` 的跨论文语义近邻句对,
   由 LLM 分成 `结论冲突 / 单篇内部自相矛盾 / 方法学分歧 / 适用范围限定 / 同题但不构成张力`
   五档,只报前四档。**相似度只是候选生成器**——它找的是"在讲同一件事"而不是"互相矛盾",
   所以报告里每一条都附了两句原文,自己看过再用。裁决同样走**编号回译**(喂进去的候选块
   不含 citekey;`单篇内部自相矛盾` 那一档模型只写「甲」/「乙」,由程序回填 citekey)。
   **看到 🔁 那一档不要去跨两篇核对数字**——问题出在它点名的那一篇自己的原文里。
   **主视野只有 `结论冲突` 与 `单篇内部自相矛盾` 两档**;`方法学分歧`/`适用范围限定`
   默认折进 `<details>`,因为**那一档不是待办,是 discussion / related work 的写作素材**
   ——"两篇的 F1 阈值 / 插补策略 / 多重比较校正不同"是文献的**永久属性**,没有任何操作
   能让它下一轮消失。真实报告里这一档通常占绝大多数(2026-08 实测 13 条里 11 条),不折起来就把真待办埋掉了。

   **五档各自该怎么处置**(⚔️ 那一档此前是空的,补上):

   | 档 | 确认它是真的之后干什么 |
   |---|---|
   | ⚔️ 结论冲突 | 见下方「⚔️ 被确认之后」——**不会自动回流概念页**,要人动手 |
   | 🔁 单篇内部自相矛盾 | **别跨两篇核对**,去翻它点名那一篇自己的原文(如附录 I vs 附录 R) |
   | 🔀 方法学分歧 / 📐 适用范围限定 | 写 discussion / related work 时展开来抄,不是缺陷 |
   | 同题但不构成张力 | 只计数,不列出 |

   **⚔️ 被确认之后**(撤稿有明确的四处处置流程,这一档没有,所以要说清楚):
   概念页**不知道**这条冲突存在——`build_topics.py` 合成时读的是句级证据,不读 lint 报告,
   下次重合成也不会把它写进页面。所以确认了一条真冲突之后**至少做这一件**:
   把结论写进 `_lint.md` 的 `## 我的批注` 区(那里是你的,生成器永不触碰),写清楚
   "哪两篇、谁的做法在什么条件下更可信",写 discussion 时回来抄;
   然后写一行 `- ack: <id> …` 把它折起来,免得下轮再问一遍。
   想让概念页本身反映这条冲突,只能手动编辑对应页的「我的批注」区
   (**生成块不能手改**,会判 conflict)。"裁决自动回流概念页"是 roadmap 项,尚未做。
3. **⏳ 陈旧论断**(纯计算):概念页论断中,支撑文献最新的一篇也已是 N 年前(默认 5)。
   **这不是判它错**——方法学论断本来就可能十年不变;它只回答"这条结论后来有没有被更新的
   工作推翻,我确认过吗"。展示**按撑着它的那篇老文献聚合**(不是按概念页平铺):
   真实分布是长尾——少数几篇老论文各撑着多条(2026-08 实测 39 条/24 篇),**可执行单位
   是那几篇**——"给撑得最多的那几篇补一轮新文献"是一个下午能做完的事,"N 条论断"不是。
   报告里直接给出集中度("其中 N 篇各撑着 ≥2 条,合计 M 条(X%),先补这几篇")与
   **执行命令**:`PYTHONPATH=. python scripts/search_pubs.py "<该篇的主题词>" --days 1825`
   (arXiv/PubMed 临时检索,不入库,命中会标注是否已在札记库;即 skill `scholar-search`)。
   ⚠️ **这一节的量是日历驱动的**:阈值是 `当前年 - --stale-years`,所以每年 1 月它自己
   就会长一截(2026-08 以当年 39 条为基线往前推:2028 年 116 条、2031 年 353 条;基线随
   年份自然上涨,2026-11 已是 61 条),
   而那次"新增"不是发现、是时钟走了一格——报告会自己在 delta 下面写一句
   「其中 N 条是因为陈旧阈值前移到 X 年才掉进来的,不是内容变化」。锚文献数上限
   `--stale-anchor-limit`(默认 20,`0` 不限),超出的收成一句"另有 N 篇"。
   已知局限:判据量的是论断的形状而不是风险(真正该问的是"这个概念库里 2022 年后有没有
   更新的候选证据"),那需要给 `find_stale_claims` 引入向量库依赖,尚未做。
4. **🕳 覆盖缺口**(纯计算):已精读且高优先级、却连任何一页的**证据池**都没进过的论文。
   **它们不等于"与这几个概念无关",更不等于"queries 漏了问题域"**——各页当前全部触及
   各自 `max_evidence` 上限,所以"碰不到"的准确含义只是**没挤进任何一页的
   top-`max_evidence`**。名单分两档:最近 3 个月新入库的单列(多半只是还没排进前 N 名),
   其余那档才值得考虑要不要开新页。**入库月认 `YYYY-MM` 前缀**,所以
   `2026-08-10`/`2026-08-np`/`2026-07-28-TFM` 这类手动批次桶(2026-08 实测 199 条,现已近千)不会再被当成
   "解析不出→当老条目"塞进"该开新页"那一档。"该开新页"那一档**按年份正序(最老优先)**
   ——年份倒序会让 `walker2009Evaluation` 这批最久没人碰的老文献永远排不进名单,
   而那批恰恰更可能是真缺口;`year` 晚于明年的(如索引里的 2045)标「元数据可疑」并沉底,
   **只标不改,不动索引数据**。判断某一篇是不是真缺口:对它手动跑一次
   `scripts/notes_search.py <该篇主题>` 看它在全库语义排名里的位置。
   各页证据厚度那张表带 `max_evidence` 列:标"饱和"的不算薄(只是复述配置),标"**薄**"的
   才是真的"库里就这么多证据";**全部饱和时收成一句话不出表**(每月重印十几行全标"饱和"
   的表是纯噪音)。已从 `config/topics.yaml` 下线的退役页单独标出,不再误报成
   "调用方没给 specs",也不算进"全部饱和"的分母。

**报告的读法有四条要紧的**:

- **先看顶部那行「本轮必须处理」**:只放硬信号(当前只有撤稿;本轮真跑时只数**未处置**的,
  已打 ⚑ 的仍列在撤稿节里但不进这行),没有就写"无"。
  紧跟其下的「本轮状态」一行两用——四项各自是 ✅ 本轮刚跑 还是 ⏸ 结转自 N 天前,
  **每项都带绝对日期和条数**(报告是磁盘上的静态文件,月度 launchd 挂了它也不会更新,
  "刚跑"是相对谁说的必须写出来)。四节之前的「🧭 派生物新鲜度」块每轮重算不结转(陈旧行
  带责任 job 与日志路径)。**✅ 只认"本轮真跑过"这件事本身,不从时间戳反推**
  ——同日先全跑再 `--offline` 窄跑时,撤稿那项写的是 ⏸ 结转自今天早些时候,不是 ✅。
- 每一节都写着自己的扫描口径与分母,frontmatter 里对应计数是 `null` 而不是 `0`——
  **`null` 现在的语义是"从来没执行过"**(跑过一次就会一直结转下去)。
- **本轮跳过的一节会结转上一次的结果并标明时效**:标题下方那条 `⏸ 本轮未执行……以下是
  N 天前那次运行的结果,不代表当前状态` 就是结转来的。所以 `--offline` 这种窄跑不会再
  把撤稿那节清空,但**结转的结论也不是当前状态**(撤稿那节的"已被概念页引用:X、Y"
  与"已被问答页引用:X、Y"同样都是那一轮的页面快照——概念页可能已经重合成过、
  问答页可能已经被重问过,动手前先核实)。
- 距上次对撞超过 45 天(`--contradiction-reminder-days` 可调)时,报告顶部与 stdout 都会
  提醒补跑。月度自动化明确不跑对撞(成本),它完全依赖人自己想起来。
- **陈旧/孤儿两节每节开头有一行 delta**:「本轮新增 N · 与上轮相同 M · 已消失 K」。
  上一版没有可比对的 ID 时会明说"本轮不做增量比对",而不是把全部条目报成新增。

**「这条我看过了,不是问题」怎么表达**——三节都支持,ID 形态各不相同:

| 节 | ID | 从哪抄 |
|---|---|---|
| ⚔️ 跨文献对撞 | 8 位哈希 `#ab12cd34` | 每条张力的 `####` 标题末尾 |
| ⏳ 陈旧论断 | 8 位哈希 `#ab12cd34`(`sha1(slug+论断文本)`) | 每条论断行末尾 |
| 🕳 覆盖缺口(孤儿) | **就是 citekey**(如 `#walker2009Evaluation`) | 每条孤儿行末尾 |

写法:`- ack: <id> <说明>`。**反引号连着复制也认**(报告里 ID 就是 `` `#ab12cd34` ``
这样渲染的,在 Obsidian 源码模式/Vim 里复制大概率把反引号带上),有序列表前缀
(`1. ack: …`)、全角冒号、大小写混排也认。

**写在哪一份文件里**——这是最容易踩空的一处:

- `output/scholar_notes/topics/_lint.md`(权威产物),**以及**
- `~/Documents/ScholarVault/02-主题/_lint.md`(vault 副本,有它自己**独立**的批注区)

**两份都读、取并集**。vault 那份的路径由 `--vault-dir` / 环境变量 `SCHOLAR_VAULT_DIR`
给,都不给时探测 `~/Documents/ScholarVault`。报告顶部会把当轮真正生效的两个绝对路径
逐字印出来——以那两行为准。

ack 生效后那条会被折叠进 `<details>` 而不再占主视野,**不是不再显示**:内容一变 ID 就变、
会重新展开(内容变了就是新问题,该重问)。**折叠对结转来的那一节同样生效**——月度自动化
固定跑 `--skip-contradictions`,对撞那节年年都是结转的,首版的 ack 在那个节奏下永远不
生效(实测 12 个月一次都没折叠上)。ack 的 ID 哪一条没对上,报告顶部就逐条列出来(最多 20 个)并说明
三种可能(抄错 / 原文变了 / 那一节本轮跳过且结转不到),不再静默丢弃。

**ack 让待办往前走,不只是不占版面**:孤儿那节的 `--orphan-limit`(默认 25)是在**分完
ack 之后**才截断的,所以把列出的 25 篇处理掉,下一轮后面 25 篇会顶上来;小标题写
「共 N 篇 · 已确认 K · 待办 N-K · 本节列出前 25 · 队列里还有 M 篇没列」(2026-08 实测
N=208,现已涨到近三百),顶部状态行也跟着写「缺口 · N 篇 · 待办 N-K」——**数字会随你干活而变小**。

⚠️ **概念页一被重合成,那一页上的陈旧 ack 会全部失效并重新报成"新增"**。这是设计如此
不是 bug:陈旧论断的 ID 是 `sha1(概念页 slug + 论断文本)[:8]`,而月度 `--affected-by`
重合成会重写论断文本,文本一变 ID 就变。语义是对的("论断改了就是新论断,该重问"),
但你会看到"我明明 ack 过的一整页又全冒出来了"。对撞那节的 `pid` 同理(哈希两侧句子原文),
孤儿那节**不受影响**(ID 就是 citekey,除非改 citekey——那要扫派生物,见 `scholar-identity-keys`)。

**ID 可以是任意字符**(不含空白与反引号):库里有一批 citekey 含非 ASCII 字符(2026-08 实测 2343 个里 40 个,现已近百),
其中 `куксенко2024Аналіз`、`đorđević2025Optimization`、`周立基于深度学习的…` 首字符就不是
ASCII。ID 在文本里靠**反引号/空白定界**识别,不靠字符白名单——所以照抄报告里印的那一串
一定管用。代价:`- ack: 我确认过了` 这种没写 ID 的行会被当成 ID(库里真有纯中文 citekey,
分不开),它会出现在"这条 ack 没匹配上"那份名单里。

## 问答归档(`topics/qa/`)——问过的问题不要再问第二遍

### 先看该不该用它(三行路由)

| 这个问题是…… | 用什么 |
|---|---|
| 概念级、会反复用、希望**自动保鲜** | **概念页** `topics/<slug>.md`;还没有就往 `config/topics.yaml` 加一条,跑 `build_topics.py` |
| 临时的、具体的、一次性的 | **`scripts/ask_notes.py`**(本节) |
| 只想看有哪些句子、自己判断 | `notes_search.py`(语义) / `notes_query.py`(role 硬门槛);写稿取证走 `scholar-write` |

⚠️ **有概念页覆盖时不要用 ask_notes**。实测撞过一次:同一个 MNAR 诊断问题,问答页
40 条证据 / 45% 引用率 / 7 条论断,而 `mnar-diagnosis.md` 是 70 条 / 100% / 34 条论断
且新论文入库自动重合成,23/40 个 citekey 还是重合的——**那 90 秒不值**。
现在 `ask_notes.py` 会在提问前自动比一遍概念页并提示,但判断权在你。

### 怎么用

`notes_search.py` 把相关句子捞给你看,答案在你脑子里、用完即弃。
`scripts/ask_notes.py` 多走一步:把「问题 + 答案 + 每条论断的句级出处 + **这次召回没覆盖到的部分**」
落成 `topics/qa/<slug>.md`,让探索**复合**而不是每隔几个月重问一遍。

```bash
PYTHONPATH=. python scripts/ask_notes.py "MNAR 诊断在纵向 EHR 上到底能不能做？"
PYTHONPATH=. python scripts/ask_notes.py "..." -q "informative missingness" -q "缺失机制可检验性"
PYTHONPATH=. python scripts/ask_notes.py "..." --dry-run   # 只看召回了什么,不调 LLM、不落盘
PYTHONPATH=. python scripts/ask_notes.py --list            # 已归档的问答
PYTHONPATH=. python scripts/ask_notes.py --verify          # 自检引用是否仍可追溯(死键/失锚)
```

- **同一个问题再问一次是原地更新那一页**(slug 由问题文本决定;空白、**白名单内的**标点(中英两套,全/半角标点等价;
  `< > = + # % / ^ &` 等保留)、零宽字符全部归一化,字母不分大小写,不掺日期),不会堆出第二份答案。
  **全角字母与数字不折半角**——`ＭＮＡＲ` 与 `MNAR` 是两页,从 PDF 复制问题时留意。`first_asked_at` 会保留,
  `generated_at` 前进。少打一个问号不会另开一页。
- **问之前会先查重**:与已归档问题接近的会提示你,附 slug、路径与**直接可粘的更新命令**
  (`ask_notes.py "<那一页自己的问题>" --slug <slug>`（**换个问法覆盖那一页没有路径**：slug 占用检查按问题身份比对，新问法必然被拒退 2）)。查重走**语义**(embedding)。注意 ask_notes 一启动就先探活
  Ollama,连不上直接退 3、**不会**进入查重(`find_similar_questions` 里"降级回词面重合并
  明说"只在探活成功后、查重那次 embed 偶发失败时才出现)。词面档的已知盲区:真正换个
  说法的重问 0.10~0.17 全漏,纯英文短问题(`AI vs ML?`)分词后为空、永远不响——别指望它。
  `--no-dedup-check` 关掉。
- **`--slug` 不会静默覆盖别人**:那个 slug 上已经躺着另一个问题时直接报错退 2,
  既不覆盖那一页,也不会把它的答案当"上一版"喂给这次的 prompt。
- `-q/--query` 是**额外检索词**,不改变问题本身:证据召回是每个 query 各检索一次后合并,
  不是拼成一句(拼接会把几个概念平均成一个语义中点,谁也召不准)。关键术语的中英两种
  写法都值得给——中文查询能命中英文原文,但概念换述的召回率实测只有 ~30%。
- 防幻觉与概念页同一套**证据编号回译**,外加一条本模块特有的:**正文里模型顺手写的
  `E31` 这类编号也会被回译成 `[@citekey]`**(越界的直接删掉并计数)。理由是编号只是
  本次召回的内部序号,页面被摘去写稿后就完全失去意义。
- 证据召回是**窄而深**(默认 28 条 / 单篇最多 3 条),不是概念页那种横扫全库:
  一个具体问题要的是把最相关那几篇挖到第 2、第 3 句。首版照抄概念页那套
  「每篇先取第 1 条再取第 2 条」的轮次制(首稿取 40/4),实测退化成「40 篇各 1 句」,
  把答案真正依据的那篇原始文献漏在了 ○ 里(概念页默认如今是 60/4)。
- 归档问答与概念页**不进主向量库**(`embed_store.sync_store` 的删除语义要求**每一个**
  调用方都把这类内容传进去,漏传的那个会在下次同步时整批删掉),`results`/`--cite` 里
  不会出现它们。但自 2026-11-26 起二者进**独立的二阶合成向量库**(`synthesis_embeddings.sqlite3`,
  ask_notes / build_topics 收尾同步;`notes_embed.py` 仅在显式 `--synthesis` 时同步它,
  普通/默认运行只同步主库),`evidence_status != "ok"` 的页——存根与
  forced 强制合成页——都不入库):`notes_search.py` 在 **dense/hybrid 且拿到查询向量**时
  附带查它(sparse 模式没有向量、不查),顶部打一行「📎 库内已有相关概念页/问答」(top-2,≥0.55),
  JSON 给 `related_syntheses`(`--cite` 提前返回、不打这行)。
  找旧问答:看那行 📎、`topics/qa/INDEX.md` 目录页、Obsidian 的 `02-主题/问答/`、
  或者直接再问一次(查重会把旧的那页指给你)。
- `com.xlbd.scholar-vault` 的 WatchPaths 现在盯 `literature_index.json` **和**
  `topics/`、`topics/qa/` 三条——归档问答落盘 qa/ 会在节流窗口(约 2 分钟)后自动
  同步进 Obsidian,不再需要等下一次索引重建。若急用或怀疑没触发,手动跑:
  ```bash
  PYTHONPATH=. python scripts/sync_vault.py --vault-dir ~/Documents/ScholarVault --force
  ```
- 「**本次召回没覆盖到的**」那一节**不是"库里没有"**。它说的只是这一次召回的
  几十条证据没能回答的部分——召回是按单个问题从 2300+ 篇里切出来的窄切片,
  **召回不到 ≠ 库里没有**。脚本会拿每条空白的文本回查一次向量库与概念页,
  命中就在旁边标「⚠️ 但库里可能有」;没有标记也别当结论,先查 `topics/INDEX.md`
  与 `notes_search.py` 再决定要不要去补文献。
  (首版这一节写的是「库里现在没有证据」,于是产出过一条「库内证据显示这类讨论
  几乎完全缺失」——而库里有一整页 300 行的综述在讲那件事。**答错了还能核对,
  指错方向不会去核对**。)
- `--verify` 除了死键/失锚,还通过 `QAAudit.bare_cites` 报生成块内**残留裸引用**(`@key`)与**残留证据编号**,同时有效键集合排除已撤稿条目与撞键(`citekey_collisions`);低于当前防线版本的页面会标 ⚠️ 并给出重跑命令(纯本地扫描,不花 LLM)。另支持 `--profile` 切换研究方向,以及在数字接地(`_grounding_result`)中把所引论文标题纳入校验池。

- **证据不足存根(2026-10-13 起)**:`ask_notes.py` 在召回之后、合成之前按分布判据判一次,
  独立来源不足就归档存根页、**不调 LLM**、退出码仍为 0(终端打 `📭` 一行与判定数字)。
  `--force-synthesize` 越过闸门(页面标注强制生成);`--dry-run` 只打印判定不落盘。
  详见上文「覆盖说明与证据不足」。

### 重问(`--reask` / `--reask-all`,2026-09-17 起)

检索参数(`-q`/`--role`/`--min-sim`/`--max-evidence`/`--per-paper-cap`)从这一版起
随每一页归档进 frontmatter(`ask_query`/`ask_role`/`ask_min_sim`/`ask_max_evidence`/
`ask_per_paper_cap`,**全量写**而不是只写与默认值不同的那些——默认值本身会随代码
演进而变,重问要复现"当年实际用的那次检索"),重问时不用自己再记一遍当年怎么问的:

```bash
PYTHONPATH=. python scripts/ask_notes.py --reask qa-mnar-ehr-1f424623   # 重问一页
PYTHONPATH=. python scripts/ask_notes.py --reask A --reask B            # 可重复,一次重问多页
PYTHONPATH=. python scripts/ask_notes.py --reask-all                    # 只打印「计划重问 N 页」,不动手
PYTHONPATH=. python scripts/ask_notes.py --reask-all --yes              # 真的按顺序全部重问一遍
PYTHONPATH=. python scripts/ask_notes.py --reask-all --dry-run          # 每页只跑召回,不调 LLM、不落盘
```

- **三级合并语义**:命令行显式给出的 `-q`/`--role`/`--min-sim`/`--max-evidence`/
  `--per-paper-cap` **覆盖**(替换,不是并集)那一页的存档值;没显式给的字段用存档值;
  两者都没有(2026-09-17 之前生成的旧页,或全新提问)退回代码默认值。
- **`--reask-all` 默认只打印计划**(多少页、每页问题)不动手——它可能一口气触发几十次
  LLM 调用,加 `--yes` 才真的执行。`--dry-run` 与两者组合时不受 `--yes` 门槛限制,
  因为它不调 LLM、不落盘。
- **批量场景单页失败不中断其余页**,跑完打印一份汇总(成功/冲突/失败各多少页、
  各自是哪几页)。退出码:本轮出现过冲突页退 1;没有冲突但出现过失败页(含 slug
  被占用的 `taken`)退 2;全部成功退 0。
- 旧页(没存过检索参数)重问时会打印一句提示,只用问题本身 + 当前默认/命令行参数。
- `--reask <slug>` 若磁盘上没有这个文件名(常见于 2026-08-17 之前的旧 digest 口径
  文件从未被重命名过),会反查存量页里有没有"按今天算法重算问题文本会得到这个 slug"
  的那一页,找到就沿用真实文件名并提示映射关系;找不到才报错(提示先 `--list`)。

## 语义检索(中文找英文表述、换述同义词用)

`jq`/`notes_query.py` 是精确子串匹配；查不到换述表达（如中文"缺失机制不可忽略"查不到英文
"informative missingness"）时改用 `PYTHONPATH=. python scripts/notes_search.py <查询...> [--role ...] [--year-from YYYY] [--year-to YYYY] [--venue VENUE] [--tag TAG] [--project PROJ] [--status active|muted|archived|all] [--include-muted] [--include-archived] [--rerank-pool N] [--json]`(默认 `--mode hybrid`=向量+BM25 关键词含 CJK 2-gram RRF 融合 + citekey 泳道,展示集经 bge-reranker 重排;默认隐藏 `muted`/`archived`,撤稿条独立硬排除)。句级证据同样只覆盖库内
约四成精读文献(1095/2743,截至 2026-10-13;实时数以 literature_index.json 为准),语义命中若
标注"该篇无精读句级证据"是真的没有,不是没搜到。

## 检索流程(四步法)

1. **先查索引**:`jq` 过滤 `literature_index.json` 的 `papers[]`,拿到 citekey / note_file / note_line;
2. **再读原文**:按 `note_file` 打开对应月札记,`grep -nF '[@<citekey>]'` 定位到该篇小节,读裁决、摘要与「全文精读」节(`〔可引用证据〕〔可反驳观点〕〔方法论借鉴〕` 是句级角色标记;历史札记可能仍是旧标记 `〔方法学创新〕〔重要发现〕〔研究背景〕`)。**句级取证不必打开 md**——直接查条目的 `highlights[]`(见下);
3. **引用**:正文用 pandoc 语法 `[@citekey]`;
4. **配书目**:直接挂全局书目 `all_references.json`(已全库去重合并,不必自己拼月度文件;配方见下)。

## 索引 schema(`papers[]` 每条)

`citekey, citekey_source("zotero"|"fallback"|"unknown"|"missing"——missing=占位键勿引用), series("auto"自动流水线|"manual"手动深读|"book"书籍按章精读), doi, arxiv_id, title, title_zh, authors[], year, month(标签 `YYYY-MM[-DD][-批次名]`,含 `YYYY-MM-主题`;取前 7 位折回自然月), journal, url, priority_tier("high"|"mid"|"low"), priority_rank, priority_score, decision("INCLUDE"|"MAYBE"), one_line(一句话用处), bucket[], role(筛选角色,非句级), confidence, flags[], has_full_text_reading, reading_source, tag_counts{role计数:citable/refutable/method}, highlights[](句级可调取,见下), note_file, note_line, note_heading, references_json, dedup_key, duplicate_of(非 null=重复条目,检索时应过滤), duplicate_months[];书籍/章节条目另有 entry_type("book"|"chapter"), isbn, book_key, publisher, edition, editors, container_title, chapter_number, page_range(文章条目不带)`

**`highlights[]`——句级取证的核心**:每项 `{role, tag, section, text}`。`role` 是按**对后续工作流的用途**的三分:
`citable`(可引用证据:含数字/效应量/可溯源结果)、`refutable`(可反驳观点:作者主张/可质疑处,写 critique 的靶子;手动精读还含对抗核验的纠错条)、`method`(方法论借鉴:可迁移的方法思路)。`tag` 是对应的中文原标记,`section` 是精读分节名(溯源用)。**书籍条目的 highlights 额外带 `pages`**(原书页码锚,如 "247"/"241-259"),写作时据此产出 pandoc 定位符 `[@key, p. 247]`;专著的 `section` 形如 `Ch.7 · pp.151-184 · <章名> · <分节>`,可直接溯源到章。工作流按 role 跨全库直取句子,无需打开 md。历史条目的 role 由旧标记规则近似映射(方法学创新→method、重要发现→citable、研究背景→丢弃),新精读由 LLM/subagent 直接精确产出。

**2026-09-17 起,概念页(`topics/`)与问答归档(`topics/qa/`)自动生成的正文引用
也带这个定位符**:书籍句级证据回译成 `[@key, p. N]`(而不再只有裸 `[@key]`),
同一论断引同一本书的不同页时逐页各开一个方括号(`[@key, p. 12] [@key, p. 40]`);
证据表那一行显示句级页码(`· p.N`),没有页码锚时退而显示章节定位。此前这两层
只有 `scripts/notes_query.py --cite`(手动取证)会产出定位符,自动生成的页面丢了
这层信息——现已补齐,首次重合成/重问就会带出来。

顶层还有 `months{}`(按**文件 stem** 键,含 month/series)、`citekey_collisions[]`(撞键警告,见下)、
`title_near_duplicates[]`(疑似同文待人工确认,见下)与 `stale_inline_citekeys[]`
(duplicate 行内键与 keeper 不一致的清单,修复走 `notes_index.py --fix-inline-citekeys`)。

**keeper 规则**(依次比较):`series:"manual"`(手动深读)恒为 keeper(即使月份晚于自动版)→ **书目更全者**
(authors/doi/journal 三项中非空的更多)→ 月份更早 → 优先级更高。所以按 `duplicate_of == null` 过滤后,
你读到的就是**最彻底的那版精读**,且不会是个作者/DOI 全空的残缺条目。

> 第二顺位是 2026-08-14 补的:此前只按月份,预印本被解析成 `anon*` 无作者条目时会因月份更早
> 压过带作者的正刊记录(实测 76 个重复簇里 6 组踩中,如 Research Square 版压过 Nature Medicine 版),
> 合并等于把完好记录换成残条。series 仍是第一顺位——正文内容比元数据完整度重要。

**判重三层**(并查集合成簇,保证传递性;每簇按 keeper 规则选权威):
1. 精确身份键:`dedup_key`(**doi: > arxiv: > isbn:(书籍/章,2026-08-25 加,编著章为 isbn:<isbn>:ch<NN>) > 场地原生 id > 规范标题 > id:兜底**)+ 规范化标题二级键;
2. 人工确认对:`dedup_overrides.json` 的 `merge[[keyA,keyB],…]`,无条件合并;
3. 标题相似度:IDF 加权余弦 ≥ **0.70** 且无身份冲突(双方都有 DOI/arXiv id 而不同、
   首作者姓氏不同、年份差 >3 → 一律不合并)时自动合并,捕获**改写题名**的漏网重复
   (预印本→正刊常改标题,两侧又都无 DOI 时精确键判不出)。

### 场地原生 id(无 DOI 的会议论文,2026-08-15 加)

`pmlr:v287/elsharief25a`、`openreview:x4UK4GadLd` —— 从 `url` 抽出(id 恰好也长在 PDF 文件名与
官方 BibTeX key 上)。它由**出版方分配**、不可变、全局唯一;而标题键是派生量,标题被解析截断
(库里出现过 "Healthcare Analytics"、"ICU ADMISSION PREDICTION" 这种残条)身份就跟着变。

⚠️ **大小写**:PMLR slug 本身全小写,归一化无害;OpenReview 的 forum id 是**区分大小写**的
base62 串,`.lower()` 会把两个仅大小写不同的 id 折成同一个键 → 并查集判成同一篇 → 落败方
标 `duplicate_of` 后被下游一律过滤 = **静默吞篇**。故 PMLR 小写归一、OpenReview 原样保留
(2026-08-15 修正;`dedup_overrides.json` 里 3 个 `openreview:` 键同步改回原始大小写)。

url 变体由 `urlsplit + parse_qs` 拆开后匹配,不依赖 query 参数顺序:PMLR 看 vNNN 之后任一 slug
形态的路径段;OpenReview 只认 path 末段为 forum/pdf/attachment/references/revisions 的 `?id=`
(group/search/venue 页的 `?id=` 是会场名/检索词,不认)。`?x=1` 无扩展名、
`?noteId=…&id=…` 换序、`attachment?id=`、`references/pdf?id=`、附件 `xxx-supp.pdf`、
以及 PMLR 官方 GitHub 镜像 `raw.githubusercontent.com/mlresearch/vNNN/…` 全部认得。
抽不出时静默退回 `title:` 键——正好回到这一层要解决的问题,所以宁可放宽也别漏。

为什么非要有这一层:实测本库 44 篇无 DOI 的 PMLR 论文,OpenAlex 只认出 33 篇且**全部经由
arXiv/PubMed**(0 篇有 PMLR 落点);剩下 8 篇在任何外部库里都不存在,**PMLR slug 是它们唯一的
正经标识符**。排在 arXiv id 之后:预印本记录没有 PMLR url、正刊记录没有 arXiv id,两者本就
拿不到同一个键,那是人工裁决层的职责。

⚠️ **改键梯规则后必须 `--full` 重建**。增量重建按 md 与 sidecar(.index.json)/references(.references.json)
三者的 mtime/size 判断是否重解析(只写 sidecar 不动 md 的回填路径因此也能触发),**不看代码
版本**,规则改了却不动文件的月份会沿用旧键。

sidecar 里的 `dedup_key` 是落盘时的快照,**磁盘上的值永不回写**——两条读取路径一律经
`_citekey_utils.recompute_entry_key()` 按当前规则重算(落到 `id:` 时才保留原值):
- 索引侧 `notes_index.build_month_entries`;
- 整篇覆盖守卫 `ingest._existing_note_dedup_keys`。

两处**必须共用同一个函数**。曾经只有索引侧重算、守卫侧直读冻结键,于是键梯一升级同一篇论文
两边拿到两个键,守卫把「本批已覆盖」算成「本批未覆盖」,同 label 重跑被误报「会丢数据」而拒写,
提示换 `--label`——而换 label 会真的产出重复札记(实测库内 43 条 sidecar 处于该状态)。

### 出版日期的精度(`date_precision`,2026-08-15 加)

⚠️ 先分清两个名字:CSL 的 **`issued` = 出版日期**、**`issue` = 期号**,毫无关系。

`PaperMetadata.publication_date` 是 `date` 类型,**必须凑齐年月日**;而 Crossref 常只给
`[[2026]]`、PubMed 常只给 Year+Month、pdf-llm 只抽得到年 —— 各来源一律补 1。于是参考文献
会渲染出论文并不存在的月份(`2026 (January)`)。

解法**不是**让 `publication_date` 可空(那会连累 `_fallback_citekey` 取年与索引的 `year` 字段),
而是新增 `date_precision: "day"|"month"|"year"|null` 如实记录精度,**只在产出层截断**:
- CSL 的 `issued` → `date_parts()`:day/month/year 各出三/二/一段;
- Zotero 的 `date` → `date_string()`:`2026-05-05` / `2026-05` / `2026`(该字段是自由文本,接受部分日期)。

`null` = 存量条目精度未知,产出层用启发式倒推(`infer_date_precision`):`(m,d)==(1,1)`→年、
`d==1`→年月、其余→日。**存量归一脚本与 regen 重写共用同一启发式**,故 finalize 不会冲掉归一成果。
已知误伤:真实"某月 1 日出版"降为月精度、真实元旦降为年精度(全库量级约 29 条与 2-3 条),
只丢渲染用的月/日,**年份永不丢**,检索与身份键完全不受影响。

一次性存量迁移:`scripts/normalize_pub_dates.py`(仅 [[Y,1,1]] 且有 DOI 的回查 Crossref 拿真实精度,
其余——含所有 [[Y,M,1]]——走启发式;
默认 dry-run,`--apply` 需带 `--i-know-this-is-a-one-shot-migration`)。**跑完别再跑**——
此后新入库的论文带真实 precision,其中不乏确实是某月 1 日出版的,重跑会误截。

### citekey 不是身份

`citekey` 是**给 pandoc 渲染引用的人读标签**,不是标识符:它由「首作者姓+年+标题首个实词」现算,
三项都可能错(实测 44 篇 PMLR 里 23 篇与官方 slug 不符——复姓被截断、首作者解析错、
论文集出版年与会议年差一年);它会撞(库里 38 个 citekey 出现多次);而且 `--fix-collisions`
会主动改写它。跨系统对账一律用 `dedup_key`。

**改过的 citekey 不会被 regen 顶回**(2026-08-15 起):`read_pdf.py` 的 `_reuse_citekeys` 在整月重建前
读上一版 sidecar,按 **dedup_key** 把现有 citekey 沿用回来;bundle 里根本没有 citekey 字段
(它是每次现算的派生量),此前 finalize/regen 会用 bundle 的旧元数据重算,把改过的键全部还原。
两侧撞键都拒绝沿用(旧 sidecar 同 dedup_key 多条 / 本批多份 bundle 同 dedup_key),退回 fallback 让
`used` 集合去消歧——否则两篇会拿到同一个显式键,而显式键不进消歧循环 = 静默撞键。
沿用的键在 sidecar 里仍标 `citekey_source: "fallback"`(`write_notes(explicit_citekey_source=...)`),
不冒充 Zotero 权威键。

校验工具:`PYTHONPATH=. python3 scripts/audit_citekeys_vs_pmlr.py`,拿 slug 当权威源反查首作者姓
与年份。改键前**先跑 `--apply --dry-run`** 看一遍将要生成的新键,确认后再去掉 `--dry-run`。
三道闸(任何一道不过就跳过并点名,绝不拼垃圾键、绝不留下半改状态):
1. 原 citekey 必须能拆出「姓+4 位年」,否则拿不到标题实词尾巴 —— 库里真实存在 23 个拆不出的
   (`molaeiFederated` 一类无年键;西里尔键 `куксенко2024Аналіз` 能拆出年、但过不了第二道
   pandoc 字符校验,同样跳过),而无年 citekey 正是 PMLR 常态
   (`publication_date` 缺失时兜底键的 year 为空);
2. 新键必须过 pandoc 合法字符校验(否则引用会在非法字符处被截断/解析不到 = 静默失效);
3. `_rename_citekey_in_note` 对 md + references.json + sidecar **先全量预检、再全量写盘,
   写盘中途失败按已写成功的逆序回滚**——要么三处都改、要么一处不动。
   返回值是**三态字符串,不是 bool**(`if ret:` 会把 `"refused"` 当成成功):
   - `"ok"` 三处都改到位;
   - `"refused"` 磁盘零改动(预检不过,或写盘失败但已回滚干净);
   - `"partial"` 写盘失败**且回滚也失败** → 磁盘半改,单列清单、优先展示、必须人工核对三处。
   三个调用方(`fix_citekey_collisions` / `audit_citekeys_vs_pmlr.py --apply` /
   `notes_index.py --fix-inline-citekeys --apply`)按三态分流:
   `refused` 与 `partial` 都非零退出/告警,但只有 `refused` 能说「磁盘未改动」;
   `partial` 时新键**已落在 md 上**,`fix_citekey_collisions` 必须把它计入 `all_keys`,
   否则同组下一条会拿到同一个新键 —— 修撞键的工具反而在磁盘上新造一个撞键。
   (曾经是 md 先写、后两处异常吞成 warning 仍返回 True:refs 没同步 → pandoc 解析不到条目;
   sidecar 没同步 → 下次重建把 md 改回旧值,撞键永远修不掉。加预检后这个状态一度只是从
   预检阶段挪到了写盘阶段,故补了回滚与三态。)

⚠️ **改键还有三个不会自己跟上的派生物**——三处写完不等于全库一致:
- **topics/ 与 topics/qa/ 页面**:正文 `[@旧键]` 指向已注销键、`_lint.md` 的孤儿 ID 失效。
  改键收尾会按页列清单并给出 `build_topics.py --affected-by <新键…>` 刷新命令;
  `--fix-inline-citekeys` 路径(旧键注销)会就地改名页面引用。
- **向量库 `embeddings.sqlite3`**:四级 chunk 的 id 都内嵌 citekey(`p:<citekey>` /
  `ab:<citekey>` / `ch:<citekey>:<NN>`(专著按章) / `h:<citekey>:<role>:<hash12>:<seq>`),
  `chunks` 表另有
  `citekey` / `year` 两列,是语义检索结果回传给写作侧的**唯一身份来源**。库一旧,
  `notes_search --cite` 就输出磁盘上已不存在的键(pandoc 渲染成 `(key?)`),而索引驱动的
  `notes_query` 输出的是新键——同一篇论文,两条取证 CLI 互相矛盾,粘进同一篇稿子就有一半
  引用挂不上书目。digest 的语义近邻注入吃的也是这两列,陈旧库会把旧键旧年份喂进 LLM 裁决。
- **已渲染的 docx**:人读/传阅成品,正文里写死了 citekey,读者据此回查会查不到。
  手动精读那份**可以**用 `read_pdf.py regen --month <月>` 重渲染——`_reuse_citekeys` 按
  dedup_key 沿用 sidecar 里的现键(见上),不会把改过的键顶回。两种异常分开:
  本月 `.index.json` **丢失** = 键会被重算顶回(当首月处理,不报错,别把 regen 当安全);
  存在但**读不出/结构损坏** = 拒绝本轮重建、退出码非 0(2026-11-30 起,回执会点名)。

三条改键路径(`fix_citekey_collisions` / `audit_citekeys_vs_pmlr.py --apply` /
`notes_index.py --fix-inline-citekeys --apply`)收尾都会调
`notes_index.announce_rekey_side_effects()`(`--fix-inline-citekeys` 只在 suffix-keeper 形态
真正改到 keeper 时调):列出受影响月份的过期 docx 与 topics/qa 页面的旧键引用清单
(给 `build_topics.py --affected-by` 刷新命令;`--fix-inline-citekeys` 路径旧键已注销,
会**就地改名**页面引用),并 best-effort
刷索引 + 跑 `sync_store`(失败只 warning + 系统通知并打出 `PYTHONPATH=. python scripts/notes_embed.py`,
不改变改键本身的成败,但调用方会以退出码 1 收场)。判据是「新键是否落到磁盘上」(OK **与**
PARTIAL 都算),不是 renamed 计数。

**第三条改键路径:`notes_index.py --fix-inline-citekeys`**(2026-09-04 起;`_global_pass`
发现 duplicate 行内键与 keeper 不一致时,finalize/索引回执都会点名并给出这条命令)。
它修两种形态:
- **stale-dup**:duplicate 所在月的 md/references/sidecar **凡存在者**(老 auto 月无 sidecar,
  只改两处)`[@旧键]` → keeper 键
  (典型成因:手动精读升级周 digest 摘要级条目时,feed 年份或截断标题让基键没被继承);
- **suffix-keeper**:keeper 所在月的 `<基键><消歧后缀>` → `<基键>`(后缀是 b…z 等 1–3 位
  小写字母,b 只是典型例;基键回归规范态,此前的
  `[@基键]` 引用自动恢复;vector/topics 派生物收尾同步)。
默认 dry-run 只出计划,`--apply` 落盘。注意退出码:`partial`(半改)与向量同步失败退 1,
但 `refused`(预检不过、磁盘未动)在这条 CLI 只打印告警、**可退 0**——自动化别拿退出码
当「已修复」的证据,看计划是否清空。别手改这三处——漏掉 `.references.json` 会让
下一次重建把旧键读回来。

向量库的兜底自愈有两层,别只依赖其中一层:
- `scripts/ingest_notes.py` 周度入库收尾会同步。它在「本周无新论文」时**也会走**——
  「本批没有新内容要嵌」不蕴含「向量库不需要动」,改键/改元数据同样让它变旧
  (只有 `--list` / `--dry-run` / `--no-index` 这三个只读入口才跳过);
- `config/launchd/com.xlbd.scholar-embed.plist`(需人工装:`bash scripts/install_embed_sync.sh`)
  照抄 vault sync 的思路,`WatchPaths` 盯 `literature_index.json` 与 `abstracts.json`
  **两个**文件,任一变动就跑增量同步。必须两个都盯:`abstracts.json` 由
  `backfill_abstracts.py` 直写 sidecar、**完全不经过索引**,只盯索引的话摘要回填完
  `ab:` 厚 chunk 要悬空到下一次无关的索引变动才生效。反过来也一样——回填摘要后
  **不需要**手动刷索引来触发重嵌,sidecar 一落盘 watcher 自己就跑。

落在 **0.45–0.70** 的对**不合并**,列进 `title_near_duplicates[]` 等人工确认——该区间实测混有
大量不同论文(短标题/截断标题尤其容易假阳性),而**误合并会静默吞掉一篇**(下游一律按
`duplicate_of` 过滤),代价高于漏合并。

裁决结果两侧都要写回 `dedup_overrides.json`,**判为不同也要写**:
- 判为同文 → 写进 `merge[[keyA,keyB],…]`,无条件合并,不受阈值变动影响;
- 判为不同 → 写进 `distinct[[keyA,keyB],…]`,此后不再出现在 `title_near_duplicates[]`。

`distinct` 只压制"请人看一眼",不影响合并(这些对本就没被合并);同一对同时出现在 merge 与
distinct 时以 merge 为准。

⚠️ **两侧的键都会被漂移检查盯着**:重建索引时 `merge` 与 `distinct` 的每个键都要能在库中找到,
找不到就逐条 WARNING「未生效」并区分「缺前者/缺后者/两侧都缺」。裁决文件从两处取并集
(仓库 `config/` + `notes_dir/`),**正常输出里未生效应恒为 0**——出现就说明某个键漂了
(元数据变动/键梯升级/札记已删),那条裁决已经悄悄失效,必须立刻核对更新。**没有这一半人工复核通道就永不收敛**:假阳性每次重建索引都原样再报,
看过多少遍都不减少,真正的新增待确认项被淹没。2026-08-14 一次性裁决 16 对(2 合并 14 判异),
`title_near_duplicates[]` 归零。

## 精读分节里的「实验方法」(2026-08-16 回填后基本都有)

分节 `heading` 是自由文本,渲染/解析/索引/嵌入/查询全链路无白名单,所以加节不影响任何存量条目。
新增的 **「实验方法」** 节按"他人照着能复现"整理:数据集/队列与划分(比例、分层、防泄漏)、预处理、
模型配置与超参(优化器/学习率/batch/epoch/随机种子/硬件)、评估协议与指标、基线及其配置、
代码与数据可得性(仓库链接、许可)。**原文未报告的项显式写「原文未报告:X」**——与出版日期那条同一
原则:空就说空,不省略、不推测填补。可移植做法打〔方法论借鉴〕,具体数字/配置打〔可引用证据〕。

**存量已于 2026-08-16 全部回填**(223 篇,`scripts/backfill_methods.py`)——原先"存量不回填"的
方针已废止,手动精读**绝大多数都有这一节**(2026-11-30 实测 615 篇中 608 篇;缺的 7 篇是
2026-08 月 6 篇 + 2026-11-Hernan疫苗 1 篇),按它取方法学证据前先确认该节存在。

回填是重读 PDF 的独立链路,不是 `regen`(regen 只按现有 bundle 重建札记、不重读原文):

```bash
PYTHONPATH=. python scripts/backfill_methods.py scan                  # 看还剩多少
PYTHONPATH=. python scripts/backfill_methods.py repair-paths --apply  # PDF 被挪走后修 pdf_path
PYTHONPATH=. python scripts/backfill_methods.py run --month 2026-07   # 回填(断点续跑)
PYTHONPATH=. python scripts/read_pdf.py regen --month 2026-07         # 必须跟这一步才进 md/索引/向量库
```

进度记在 `output/scholar_notes/manual/backfill_methods_progress.json`,每篇一存,中断不丢。
`--force` 是**替换**已有那节(不是并排插两节)。产出过不了校验(少于 3 句 / 无页码锚 /
缺「原文未报告」/ 缺「代码与数据可得性」)就不写盘,留给下轮重跑——宁可空着也不写半成品。

⚠️ **回填件与手写件质量不同源**:回填是 sonnet 读全文一次成稿,没有 agent 亲读交叉核验那一轨。
实测抽检一篇逐条比对 PDF(28 条断言、0 编造),但取证到关键数字时仍建议回原文复核页码。
非实证论文(综述/观点/撤稿声明)本节只有三五句、明说"本文无实验",这是正确行为不是漏读。

只有摘要的降级篇(`has_full_text_reading == false`)本节通常很短或整节都是「原文未报告」,
这是正确行为——单跳 prompt 明确要求"仅在可得文本确有报告时"才写,防止照着摘要编造超参。

## 阅读深度量尺 `reading_depth`(⚠️ 库里并存两代精读,取证前先看这个)

条目上还有一把阅读深度量尺:`reading_depth, fulltext_chars(真正喂进 LLM 的正文字符数),
fulltext_chars_raw(抽取到的原始正文长度), fulltext_truncated`。

`reading_depth` **四态**(与仓库 `src/scholar/schema.py` 的字段注释逐字一致)+ 极少数 manual
自由文本脏值(2026-11-30 实测 3 条:`full` / `manual-full-text` / `full_23_pages_two_window_read`,
按 chunked 对待;schema 无取值校验、索引原样透传):

| 值 | 含义 |
|---|---|
| `chunked` | manual 全部(含上述脏值) + book + 开关打开后的 auto |
| `single-call` | auto 单跳 |
| `unknown-legacy` | 仅 auto 存量条目(由回填写入) |
| 键缺失 / null | 只可能出现在 `has_full_text_reading == false` 的非精读条目上 |

**下游(`notes_query` / skill `scholar-write` / Obsidian vault)必须这样用**:

- `unknown-legacy` = **深度未知**,可能只覆盖正文前 40k 字符、且集中在靠前的几页(方法/结果常被砍掉)。
  这批条目一律**不重跑**(重跑要数千次 LLM 调用并改写全部历史 md/references/vault,爆炸半径远超收益);
  真要引用其中某篇时,走 skill `read-paper` 对那一篇**手动重读**——个案实测能从十来条句级标记涨到 57 条,
  是效果最好的补救。
- **别按 `highlights` 条数横向排序取证**:新老两代精读的产出密度天差地别,按条数排会系统性偏向新札记。
  要比"读得深不深"请看 `reading_depth`,不要拿 `tag_counts` 当代理指标。
- `fulltext_truncated`:**缺失 = 未知**,`false` = 确认未截断,二者禁止混同(`fulltext_chars` /
  `fulltext_chars_raw` 同理,存量回填一律留缺失,不猜不填)。
- 成因拆开(2026-09-05 起,同样缺失 = 未知):`fulltext_truncated_by_total_cap`(过了单页上限仍长于
  max_chars,丢的是尾部;两轮读能救)/ `fulltext_truncated_by_page_cap`(某页被单页上限削掉后半,
  抬总上限**无用**)/ `fulltext_tail_chars`(两轮读第二轮喂进去的尾段字符数,None = 没跑第二轮)。
  两者可同时为真。**挑「最该重跑的几篇」看 by_total_cap,不要看 truncated**。第二轮的分节以
  「附录·」前缀并入 sections,取证时能分清一句话来自正文还是尾段。

```bash
# 取证前先分层:看这批候选各是什么深度
jq -r '.papers[] | select(.duplicate_of == null and .has_full_text_reading)
       | [(.reading_depth // "MISSING"), .series, .citekey] | @tsv' literature_index.json | sort | uniq -c

# 只要读得最彻底的(manual 深读 + 开关打开后的 auto 分块精读)
jq -r '.papers[] | select(.duplicate_of == null and (.reading_depth == "chunked"
       or (.series == "manual" and .reading_depth != null)))
       | [.citekey, .month, .title] | @tsv' literature_index.json
```

## 裁决与精读的「来源」字段(2026-10-13 起,谁做的判断/谁读的)

条目上有两组来源键,回答「这条裁决/这份精读**实际**是哪个模型做的」。**缺失 / None = 未知**,与 `fulltext_truncated` 同一套「缺失≠false」口径——不要把 None
当成某个默认模型,也不要按时间线去猜。(老 sidecar、老 digest、md 降级解析的 43 个月原本
没有这些键;WO-3 回填(2026-10-13)后 `decision_source`/`provenance_origin` 已全库都有,
老 digest 条目补了 `decision_model` 等**请求值**且 `decision_model_verified=false`;md 解析
月份仍没有 `decision_provider` 与任何 `closeread_*` 键。)

| 键 | 含义 |
|---|---|
| `decision_source` | `digest`(filter 流水线 LLM 裁决)/ `manual`(手动精读)/ `manual_pick`(用户在 digest 候选里手选,覆盖了 LLM 判断)/ `keyword_fallback`(关键词兜底;含黑名单预过滤与显式白名单两种 stage,黑名单是 LLM 前的
确定性预过滤)/ `promotion-scan-2026-08-08`(2026-08-08 复审升级 MAYBE→INCLUDE,WO-3 回填)/ `unknown-legacy`(来源不可考,WO-3 回填,**不按时间线猜**) |
| `decision_provider` / `decision_model` | 实际应答的 provider / 模型。`decision_model` = 应答方自报的模型 id,取不到退回**请求值** |
| `decision_model_verified` | `true` = `decision_model` 是应答方自报值;`false` = 只是请求值(回退链换人后可能不准);None = **没有可记的模型**(手选/确定性阶段,不等于无裁决——manual 均无可记模型,146 条是显式 None、469 条是键缺失,但都有 INCLUDE);键缺失(老 md 解析月)与 None 同样按未知处理 |
| `decision_prompt_version` / `decision_at` | 裁决 prompt 指纹(如 `filter-v3@08540624`)/ 裁决日期 |
| `closeread_provider` / `closeread_model` / `closeread_model_verified` | 精读同上;分块深读取**汇总步**那次调用 |
| `closeread_prompt_version` / `closeread_at` | 精读 prompt 指纹(`closeread-single` / `closeread-chunked` / `manual-synth` + `@md5前8位`)/ 精读日期 |
| `closeread_final_by` | 仅 manual:agent 亲读终稿的署名(自由文本原样保留,**不是规范模型名**,别拿来分组) |
| `provenance_origin` | `native` = 新写入时就带应答者留痕;None = 老条目(WO-3 回填会写 `backfill-*` / `unknown-legacy`) |

manual 条目的 `closeread_model` 是**脚本草稿**的模型(终稿覆盖精读后仍保留草稿的模型信息),
终稿署名单独在 `closeread_final_by`。原有的 `model` 字段在 digest/sidecar 里仍是**请求值**,语义不变。
被手选覆盖的 LLM 原判在 digest/sidecar 的 `filter_decision.llm_decision_before_override`
(被用户推翻的 EXCLUDE 就是现成的漏判样本)。这些键**不写进 md 正文**,只在 sidecar 与索引里。

## 查询配方(在本目录下执行)

```bash
# 关键词检索(标题+一句话用处),排除重复条目 —— 最常用
jq -r '.papers[] | select(.duplicate_of == null)
       | select((.title + " " + .one_line) | test("MNAR|missing|缺失"; "i"))
       | [.citekey, .month, .priority_tier, .title] | @tsv' literature_index.json

# 只要 INCLUDE 且有全文精读的高优先级文献
jq -r '.papers[] | select(.duplicate_of == null and .decision == "INCLUDE"
       and .has_full_text_reading and .priority_tier == "high")
       | [.citekey, .note_file] | @tsv' literature_index.json

# 按年份区间 + 按方法论借鉴标记数排序
jq -r '.papers[] | select(.duplicate_of == null and .month >= "2025-01" and .month <= "2025-12")
       | [(.tag_counts.method // 0), .citekey, .title] | @tsv' literature_index.json | sort -rn

# 【句级调取】某主题下所有"可引用证据"(带出处 citekey+section),写作直接取证
jq -r '.papers[] | select(.duplicate_of == null)
       | select((.title + " " + .one_line) | test("MNAR|缺失"; "i"))
       | . as $p | .highlights[] | select(.role == "citable")
       | [$p.citekey, .section, .text] | @tsv' literature_index.json

# 【句级调取】某篇的所有"可反驳靶子"(写 critique 用)
jq -r '.papers[] | select(.citekey == "mesinovic2025Dynagraph")
       | .highlights[] | select(.role == "refutable") | .text' literature_index.json

# 【句级调取】全库"方法论借鉴"灵感库
jq -r '.papers[] | select(.duplicate_of == null)
       | . as $p | .highlights[] | select(.role == "method")
       | [$p.citekey, .text] | @tsv' literature_index.json

# 定位并阅读某篇的精读原文
grep -nF '[@xu2026Development]' 科研札记_2026-05_全文精读.md   # 拿行号后 Read 该节

# 配书目:直接用全局书目(已全库去重合并,含全文精读+手动精读+书籍精读三系列)
jq -r '.citekey_collisions' literature_index.json               # 必须为 [] 才能安全引用
pandoc draft.md --citeproc --bibliography=all_references.json -o draft.docx
# (按 role 取证 → 写稿 → 出稿的完整写作流:skill `scholar-write`;检索 CLI:scripts/notes_query.py)

# 体检:索引是否落后于札记(数量不一致→先跑 scripts/notes_index.py)
# 注意口径要对齐:months 按文件 stem 键,含 auto+manual 两系列,不能直接对 wc -l 全文精读
ls 科研札记_*_全文精读.md | wc -l; jq '[.months[] | select(.series=="auto")] | length' literature_index.json
# 两数应相等;months 另含 manual+book 两系列,不能拿 wc -l 全文精读 直接对 papers 总数
```

## ⚠️ citekey 注意事项(重要)

- 多数 citekey 是 **headless 兜底键**(`作者姓+年+标题词`,`citekey_source: "fallback"`),**不是** Zotero/Better BibTeX 权威键。跨系统对账(Zotero、他人书目)一律以 **DOI / dedup_key** 为论文身份,citekey 只在「本索引 + 对应月 references.json」闭包内有效。
- `citekey_collisions` 非空 = 不同论文(双方都是 keeper)共用同一键;`build_all_references` 会把该键**整键剔除**、两篇都渲染成 `???`(不是只留一篇)。在 XLBDTranslator-dev 仓库跑 `python scripts/notes_index.py --fix-collisions` 自动改键(保最早月不动,后出现者加 b/c 后缀,md+references.json 同步改;**无 dry-run,一跑就落盘**)后重建再合并。
- **升级为权威键的路径**(人在时做):按索引 DOI 批量导入 Zotero → BBT 生成正式 citekey → 论文 md 里 `sed` 替换旧键 → bibliography 换 BBT 自动导出。

## 可拷贝到论文项目 CLAUDE.md 的片段

```markdown
## 文献库
精选文献札记库(按周入库、按月回填,含全文精读)在:
`/Users/xiaolibird/Documents/GitHub/XLBDTranslator-dev/output/scholar_notes/`
找文献四步法:1) jq 查该目录 literature_index.json(过滤 duplicate_of==null),
或按 role 取证 `python /Users/xiaolibird/Documents/GitHub/XLBDTranslator-dev/scripts/notes_query.py <关键词> --role citable|refutable|method`;
2) 按 note_file+citekey grep 定位札记原文精读节;3) 正文引用 [@citekey];
4) 书目挂该目录 all_references.json(全库已去重合并;先确认 citekey_collisions 为空)。
要读原文 PDF:`python /Users/xiaolibird/Documents/GitHub/XLBDTranslator-dev/scripts/locate_pdf.py <citekey|DOI|arXiv号|标题>` 直接给出本地路径
(citekey 文件名直命中→Zotero→札记索引→Spotlight 四级回退;退出码 1=本地没有高置信匹配,
需去下载;两个脚本都按自身位置定位仓库,cwd 无关)。
详细配方读该目录的 AGENTS.md。⚠️ citekey 是兜底键,跨系统对账以 DOI 为准。
```
