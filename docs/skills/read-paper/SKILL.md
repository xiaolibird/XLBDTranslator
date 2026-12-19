---
name: read-paper
description: 手动把一篇 PDF 文献做**深度全文精读**并归档进本机科研札记文献库。当用户说"精读这篇 PDF/read paper/手动精读/深读这篇论文/把这个 PDF 加进文献库"并给出 PDF 时使用。区别于自动流水线：agent 亲自读完整本 PDF + 脚本双轨交叉核验，力求彻底通读。
---

> 真相源：本文件在仓库 `docs/skills/read-paper/SKILL.md`；改完须跑
> `bash scripts/install_skills.sh` 同步到 `~/.claude/skills/`。

# 手动 PDF 深度精读（agent 亲读 + 脚本交叉核验）

仓库：`/Users/xiaolibird/Documents/GitHub/XLBDTranslator-dev`（命令都在此目录、加 `PYTHONPATH=.` 运行）。

产物归档为独立的 `科研札记_YYYY-MM_手动精读.{md,docx,references.json,index.json}` 系列，
并进入 `output/scholar_notes/literature_index.json`（手动深读是 keeper，论文写作 agent 优先读到它）。

## 协议（严格按序）

### 1. ingest —— 脚本先出草稿

**单篇：**
```bash
cd /Users/xiaolibird/Documents/GitHub/XLBDTranslator-dev
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/read_pdf.py ingest <pdf 路径> [--month YYYY-MM] [--title "手动标题"] [--profile <name>]
```

（`--profile <name>` 可覆盖当前激活的研究方向 profile，按对应研究画像生成「对我研究的联想」。）

**批量**：`ingest` 的 `pdf` 参数实际是 `nargs="+"`，支持多路径混写、目录展开、`-r` 递归子目录；
一条命令即可把一批 PDF 都推上草稿：
```bash
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/read_pdf.py ingest a.pdf b.pdf                    # 多个文件
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/read_pdf.py ingest ~/Downloads/待读/              # 整个目录（非递归）
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/read_pdf.py ingest ~/Papers/ -r                   # 递归子目录
```
`--title` 只对单篇有意义（多篇/目录时元数据解析失败的条目会退化成 `anon*` 键，事后单独对
那一篇重跑 `--title` 即可，不影响同批其余篇）。批量按文件名去重（真实路径 resolve 后），
同一篇不会因写法不同被读两遍。

它抽全文、拉 Crossref/arXiv 权威元数据、分块通读出**脚本草稿**，落 `output/scholar_notes/manual/<月>/<paper_id>.paper.json`（status=draft）。每篇单独打印 **bundle 路径**与 **「亲读范围」那一行**（总页数 + 20 页窗口切分，第 2 步照它读）。

已 final 的 bundle **不会被覆盖**，只打印 `⛔ 已 final（在 <月> 桶），跳过`（确需重跑加 `--force`，会丢弃已有核验成果）。守卫**跨月份桶**生效：同一个 PDF 在上个月已精读过，这个月再跑同样被拦——括号里的桶名就是保护它的那一月，不必困惑「我这个月没读过」。写了 `close_reading_final` 却忘翻 `status` 的 bundle 同样受保护。

输出最末的 **「⚠️ 需要注意」块** 必看：索引里已有同文（别白读一遍几个月前已精读的）、元数据不全（来源 `pdf-llm`/`pdf-only`、零作者、或 DOI 与 arXiv 皆空——会退化成 `anon*` 键、书目缺 DOI/卷期页、`dedup_key` 退化成非 DOI 键；块里带「原因：…」行的多是 arXiv/Crossref 查询遇网络瞬断，网络恢复后**单独对那一篇**重跑 ingest 即可补齐，或加 `--title "精确标题"`——批量时 `--title` 不生效且会在这里报出来）、脚本草稿状态非 `ok`（见下方五态）、ingest 失败。

⚠️ **动手前先查索引里有没有同文——ingest 的「已有同文」提示来得太晚。** 那条提示印在跑完之后，
此时 LLM 额度已经烧掉了。实测踩过：2026-07 桶里躺着 4 个 ingest 失败留下的 draft 残留，
看上去像「没读完的欠账」，就 `--force` 重跑了一遍，跑完才被提示这 4 篇**早已在
`科研札记_2026-07_手动精读.md` 里完整入库**（highlights 25–74 条、`reading_depth=chunked`、
`reading_source=manual-pdf`），白烧 88 块分块通读。
**残留的 draft bundle ≠ 待办**：ingest 失败会留下 draft，而那篇论文完全可能后来由别的路径读完了。
所以看到 draft 先按 citekey / 标题查 `literature_index.json`：
```bash
/Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 -c "
import json;ps=json.load(open('output/scholar_notes/literature_index.json'))['papers']
for p in ps:
    if '关键词' in (p.get('title') or ''):
        print(p['citekey'], p.get('series'), p.get('month'), p.get('reading_depth'), len(p.get('highlights') or []))"
```
**查到已入库后，分两种情况——不要一律当垃圾清掉**：

- **旧版已是核验过的完整终稿 → 丢弃新草稿**。判据：md 小节里 8 个标准分节齐全、末尾有
  「交叉核验记录」、highlights 数量与篇幅相称（229 页博论 74 条 / 12.8k 字符是健康的）。
  此时新跑的脚本草稿只有几十句且未核验，合并只会稀释。把 draft 挪进
  `manual/_stale_drafts/<时间戳>/`（**带月份前缀**避免跨月同名覆盖），并在同目录写一份
  `_why.json` 记下依据，免得日后翻到又当成欠账。
- **旧版明显读得不全 → 合并，别另起炉灶**。判据：分节缺失、没有交叉核验记录、
  或篇幅与页数严重不匹配（几百页的书只有两三千字）。做法是把新的完整精读写进**同一个
  bundle** 的 `close_reading_final` 再 finalize——手动深读会成为 keeper、旧条目自动标
  `duplicate`（ingest 末尾那句「继续 finalize 则手动深读成为 keeper」就是这个机制）。
  **不要**为了「保留两版」去造第二个 citekey，那会让同一篇论文在库里裂成两个身份。

**看 `draft_status`**（五态，2026-09-04 起）：
- `ok`：有草稿、全部块通读成功——走下面正常协议（2–5 步，你亲读核验脚本草稿）。
- `degraded`：**有草稿，但部分块通读失败**——`draft_note` 写明失败块号。仍走正常协议，但失败块
  覆盖的页段草稿是空白，核验时必须自己从 PDF 补齐那几段（别把「草稿没写」当成「原文没有」）。
- `synth_failed`：块通读有成功、**汇总步失败**，无草稿——`draft_note` 带真实原因（LLM 调用异常
  或返回不可解析 + 长度/预算）。脚本轨缺失，改走「回退协议」。
- `api_error`：LLM 无额度/鉴权失败（402/401/403），无草稿——改走「回退协议」。
- `empty`：全部块通读失败，无草稿——改走「回退协议」。
无草稿的三态 ingest 末尾都会打印回退协议提示，且进「⚠️ 需要注意」块。

**看 `draft_note`**：`draft_status: ok` 时它通常为空；若出现「块笔记超汇总预算」，说明这篇太长
（块数 × 单块笔记长度 > 66000 字符），汇总时每块笔记都被均摊裁剪过——**被裁的部分不在草稿里**，
亲读核验时对论文后段（结果/局限/附录）不能依赖草稿，必须自己从 PDF 补齐。

**`--context "本批阅读目的"`**（可选）：分块 LLM 手里只有配置里的静态研究画像，凡不匹配的论文
「对我研究的联想」一节会一律写成「与我研究无关、不必强行建立关联」——而那可能正是你这批要读的
地基文献（2026-09-03 景观四篇中三篇如此）。批量 ingest 时用 `--context` 把「为什么读这批」告诉它，
只影响那一节。

### 2. 亲读整本 PDF（不可跳过）
用 **Read 工具**按 ingest 打印的「亲读范围」窗口**从头读到尾**读完整篇 PDF（`Read <pdf>` 带 `pages` 参数循环），
**不允许**只读摘要/结论就下笔。边读边记：研究问题、方法与数据、关键数字与效应量、图表/附录要点、局限。

**判草稿「编造」之前，必须先确认自己已读到最后一页。** 曾经只读到 31 页 PDF 的第 12 页，
就断言草稿引用的 Table 15/21/24 是脚本瞎编——那些表在第 13 页之后的附录里，每个数都对。
附录（补充表、敏感性分析、完整超参）恰恰是脚本草稿最爱引、也最容易被误判为伪造的地方。
若「亲读范围」显示**页数未知**（PyMuPDF 读不出），自己先确认总页数再动笔。

### 3. 交叉核验（先独立、后对照）
- 先基于**你自己的通读**写分节精读；
- 再打开 bundle 的 `close_reading_script`，**逐条比对**：每个数字、效应量、样本量、方法主张都回到 PDF 原文核验；
- 分歧一律**以你从 PDF 亲证的为准**；脚本有而你漏的，抽查属实才保留；脚本编造/串页的，删。
- **自动数值与逐字引文防线**：`verify_citable_numbers` 按 token 级等值比对（拦截子串假命中与编造数字，容忍 `0.488`↔`48.8%`、`3e-4`↔`0.0003` 等值写法，将未能回查到正文的「可引用证据」降级为普通句），在 `ingest` 草稿与 `finalize`/`regen` 终稿出口共同执行（终稿需 `pdf_path` 在场且可抽取文本）；核验包含逐字引句或页码定位时，可用 `src/scholar/quote_verify.py`（`quote_verify`）与下方 `shot_pdf.py` 截图双轨复核原文，不放过抄错或串页。

🖼 **核对数字、表格、图时，看原文版面截图，别只信抽取出来的文本**（2026-09-20 起）：
```bash
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/shot_pdf.py <pdf 路径> --pages 8 10-11 --labels "Table 2" 图3
```
它打印每张图的路径，用 **Read 工具打开看**。文本抽取在双栏论文上会左右栏交错、表格会行列串位——
脚本草稿引错数字多半出在这里；图上的数字就是原文的数字。逐格复算一张结果表（如「作者称 84%，
复算 75%」那种核验）直接对着表格截图数，比对着抽取文本数可靠得多。标签中英文都认
（`Table 2`/`表2`/`Extended Data Fig 1`/`Table A6`/`Supp Fig 20`）；页码按札记口径自动判别
（期刊印刷页或 PDF 页序）。回执里 `← 裁不准，已退回整页` / `← 按图注宽松匹配` 要留意。

### 4. 写回 bundle（终稿）
把合并终稿写进 bundle 的这两个字段，并把 `status` 改为 `"final"`：
- `close_reading_final`：严格 `CloseReading` JSON —— `{"from_full_text": true, "source": "manual-pdf", "sections": [{"heading": "研究问题", "sentences": [{"text": "…", "tag": null}]}, …]}`。
  分节建议：研究问题 / 方法与数据 / **实验方法** / 结果与效应量 / 图表与补充材料要点 / 局限与可质疑点 / 对我研究的联想 / 逐节通读要点。
  其中 **实验方法** 节（2026-08-15 新增，存量已于 08-16 全部回填）：从原论文整理，标准是「他人照着能复现」——数据集/队列与划分（比例、分层、防泄漏措施）、预处理、模型配置与超参（优化器/学习率/batch/epoch/随机种子/硬件）、评估协议与指标、基线及其配置、代码与数据可得性（仓库链接、许可）。**原文未报告的项要显式写「原文未报告：X」，不许省略、更不许推测填补。**
  每项尽量标原文页码；可移植的做法打〔方法论借鉴〕，具体数字/配置打〔可引用证据〕。
  ⚠️ **「代码与数据可得性」最容易漏**——论文的 Code/Data availability 声明排版上紧挨参考文献、离方法节很远，读到那里时注意力已经松了。实测漏过一次（原文 p.11 明写 GitHub + Zenodo 链接，精读里整个维度消失）。务必单独写一句，有链接就抄全，没有就写「原文未报告」。
  句级 `tag` **只用**三值之一或 null（按对后续工作流的用途）：`"可引用证据"`（含具体数字/效应量/可溯源结果）/ `"可反驳观点"`（作者主张/可质疑处，写 critique 的靶子）/ `"方法论借鉴"`（可迁移的方法思路）。纯背景/动机置 null。这些句子会被索引聚合成 `highlights[]` 供工作流按 role（citable/refutable/method）跨库检索。
- `cross_check_report`：`{"corrected": [{"page": 7, "note": "脚本写 AUC=0.91，原文 Table 2 为 0.87，已改"}], "added": ["脚本漏了敏感性分析…"], "verified_count": 23}`。
  ⚠️ **形状是机器门禁**：报告必须是 JSON 对象，`corrected`/`added` 必须是**数组**。写成字符串会被
  逐字符切成十几条假纠错条，因此现在会被直接拒收并在 finalize 输出里点名（见第 5 步）。
  `verified_count` 显式写 0 的 bundle 也会被拒——核验了几项就写几项。
  纠错条会渲进札记的「交叉核验记录」节但**不打句级 tag**：实测这类条目里压倒性是「草稿写错了」
  而非论文本身的可质疑处，打成〔可反驳观点〕会污染 `scholar-write` 的取证轴。论文级的可质疑处
  请写进 `close_reading_final` 的「局限与可质疑点」节。
- `one_line`（顶层，可选但推荐）：一句话说清这篇对研究者的用处（≤30字），会成为索引的「一句话用处」检索字段；脚本失败时它是占位符，务必覆盖。

（保留 bundle 其余字段不动；用 Read 读原 bundle → Write 回写整个 JSON。）

⚠️ **`sections` 不许出现占位符——落盘的才算数。** 实测踩过：一篇 24 页论文精读做完了，
回写时 `close_reading_final` 却成了 `{"from_full_text": true, "source": "manual-pdf",
"sections": "SEE_ABOVE_PLACEHOLDER"}`——正文一个字没进文件（同批 `cross_check_report`
反而写得完整正确，所以从产物上看很像"成功了"）。诱因是**整份 bundle 一次 Write 太长**
（含 `close_reading_script` 时轻松几万字符），于是把最长的字段偷懒成一句占位符。
后果是 finalize 判该 bundle 结构非法、**整月拒绝重建并退出码 1**。

**bundle 大（>30KB）或 sections 长时，改分步落盘**：先把 `close_reading_final` 单独写成
一个临时 JSON 文件（可分多次 Write/Edit 逐节追加），确认它是合法 JSON 后再 merge 回 bundle：
```python
import json
crf = json.load(open('<临时文件>'))                       # 合法性在这一步就暴露
p = 'output/scholar_notes/manual/<月>/<paper_id>.paper.json'
d = json.load(open(p)); d['close_reading_final'] = crf; d['status'] = 'final'
json.dump(d, open(p, 'w'), ensure_ascii=False, indent=2)
```
**写完必须自检**：读回 bundle，确认 `close_reading_final['sections']` 是 **list**（不是 str）、
每个元素是 dict、各节句数与你的终稿对得上，再进第 5 步。

⚠️ **句级 `page` 必须是字符串，写成整数会让整月重建把这篇拒收。** `CloseReadSentence.page`
的类型是 `Optional[str]`（书籍链路要放 `"241-259"` 这种区间，所以是 str 不是 int）。标页码时
很容易顺手写 `"page": 7`，pydantic 会对每一句报 `Input should be a valid string`——一篇 82 句
的精读就是 77 条 validation error，finalize 打印 `⛔ bundle 结构非法，跳过` 然后**按剩下的
bundle 重建整月**，这篇静默不在产物里。实测踩过：DrFuse 那篇核验全做完了，第一次 finalize
出来 95 篇、它不在其中，回看日志才发现。
自检时把 `page` 一并查了（顺带查 `tag` 只用三值或 null）：
```python
tp = {type(x.get('page')).__name__ for s in crf['sections'] for x in s['sentences']}
tg = {x.get('tag') for s in crf['sections'] for x in s['sentences']}
assert tp <= {'str', 'NoneType'}, tp          # 整数会被拒收
assert tg <= {'可引用证据', '可反驳观点', '方法论借鉴', None}, tg
```
`cross_check_report` 里 `corrected[].page` 是另一回事，那里用 int 正常——别把两处搞混。

### 5. finalize —— 归档
```bash
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/read_pdf.py finalize <bundle 路径>
```
它从当月**全部 final bundle** 重建手动精读四件套并刷新索引（同月可多篇追加、幂等）。
交叉核验报告会自动渲染为精读末节「交叉核验记录」。

📁 **finalize 收尾会把 PDF 归位**（2026-09-20 起）：本月 `pdf_path` 还在 `~/Desktop/Lab/Reading/` 之外的
PDF（Downloads、会话临时目录……）会被**移动**到 `Reading/<目录>/<citekey>.pdf` 并回填 `pdf_path`，
回执里每篇打一行 `📁 PDF 已归位`。为什么：ingest 只记路径、不管文件在哪——盘点时 333 篇里有
31 篇散在 Reading 之外，4 篇已随目录清理丢失成了死链。目标目录规则：
- `finalize --reading-dir 2026-09-20-SM源头`：显式指定（**一批论文有共同主题时用这个**，目录名 = `日期-主题`）；
- 不指定时：桶名带日期（`--month 2026-09-11-异配图GNN`）就用桶名；纯月份桶用精读当天建纯日期目录。
- 已在 Reading 下的 PDF **不挪、不改名**（那是用户手工摆好的）；`⚠️ pdf_path 是死链` 表示文件已经不在了，要重新下载。
- 不想搬加 `--no-home`；事后补跑：`PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/relink_manual_pdfs.py --month <月> --home [--reading-dir <名>] --apply`（不加 `--apply` 是 dry-run）。
- **agent 自己下载来读的 PDF 别放会话临时目录**——会话一结束就没了。直接下到 `Reading/<日期-主题>/` 再 ingest。
- 书籍系列（`read-book`）不走这一步：书的路径同时写在 `books/<书>/book.manifest.json` **和各章 json** 里，要手动一起改。

🖼 **finalize 会自动生成原文截图并嵌进 md 与 docx**（2026-09-20 起）：证据句的页码 → 整页截图
（节末「【原文页面】」给链接，不内嵌，免得月度 md/docx 膨胀）；证据句提到的图/表 → 按图注裁剪，
**紧跟在第一次提到它的那句下面**内嵌（每张只嵌一次）。落 `output/scholar_notes/assets/shots/<citekey>/`。
所以**写精读时把图表标签写进句子**（「Table 2 显示……」「Fig. 2c：……」）、**句级 `page` 尽量标**——
这两样决定了哪些图会出现在札记里。要点：
- 裁不准的**不会乱裁**，退回图注所在整页；全文找不到图注的（补充材料里的 Supp Fig、投稿版 PDF 把
  图注集中列在文末「Figure legends」而图单独排版）在节末 `> 未能截到：…` 如实列出。
- 截图是派生物：不进 highlights、不进向量库、不进 git（vault 已 ignore）、不进 iCloud 备份；
  丢了重跑 `regen --month <月> --no-topics` 即可重建（`--no-topics` = 证据句没变，别触发概念页重合成）。
- vault 同步会把被引用的截图硬链接进 `~/Documents/ScholarVault/assets/shots/` 并改写链接。
- 目前只覆盖**手动精读**系列（有 bundle 的 `pdf_path`）；自动月度/周札记与书籍系列还没接。

⚠️ **finalize 会在动库之前先止损**：整月重建是**整篇重写**，一份 bundle 被拒收就等于把那篇
已归档论文从 md/references/sidecar/索引/书目/向量库里一起删掉。所以如果本轮重建会**净删除**
上一轮已归档的条目，finalize 会**整月一字不动**并打印 `⛔ … 整月未改动`，退出码 1。
处理方式：修好被点名的 bundle JSON 再重跑。确实不想要那几篇了才加 `--allow-removals`。

⚠️ **finalize 的输出有两条必看行**：
- `⏭ 跳过 N 篇 draft（未 agent 核验）` —— 这些还没做核验；
- `⛔ N 篇 bundle 读不出/结构非法，**未入库**` —— 这些**核验做完了但 JSON 坏了**，一篇都没进库。
  看到它必须修好那份 JSON 再重跑 finalize，**不要**重做核验。
  另：bundle 的 `month` 字段必须与它所在的 `manual/<月>/` 目录一致，否则 finalize 直接拒绝
  （按月重建会扫空桶，那篇会静默消失）。

⚠️ **finalize 打印「向量库已同步」之后还有一步：概念页刷新子进程（`build_topics.py`），最长 40 分钟**。
此前这一步在日志上完全静默，父进程 0% CPU、S 态干等子进程，两次被当成「僵死」kill 掉
（一次 28 分钟、一次 3 分 40 秒），而 kill 掉父进程**子进程并不会死**——它被 init 收养继续写
`topics/*.md` 近两小时，人再重跑 finalize 就与孤儿并发写同一批概念页、双份烧额度。
2026-09-04 起的行为：
- 向量同步之后会打一行 `🧵 开始概念页刷新（…）：子进程最长 2400s（约 40 分钟）… stdout 实时落 logs/topics_refresh/…`，
  再打 `🧵 已发起概念页子进程 pid=…`；结束打 `🧵 概念页子进程 pid=… 结束：退出码 …，耗时 …s`。
  **看到第一行就说明归档已完成、进程在等概念页，不是卡死**——请等它跑完，或看那个日志文件的实时进度。
- 确实要中断：直接 Ctrl+C / kill 父进程即可，子进程组会一并终止（SIGTERM/SIGINT/SIGHUP 都转发；
  `kill -9` 拦不住，那时用 `pgrep -f build_topics.py` 手动清）。中断的代价是**本轮概念页不刷新**，
  归档本身（md/sidecar/索引/向量库）已完成，无需重跑 finalize；补概念页跑
  `PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/build_topics.py --affected-by-note "<本月手动精读 md 路径>"`。
- 若「向量库已同步」都没打印、进程就长时间 0% CPU，才是真的卡在向量同步（多为 Ollama 没起来）：
  抓栈（`py-spy dump --pid <pid>` 或 `sample <pid> 5`）再 kill，随后起 Ollama 补跑一次增量同步：
```bash
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/notes_embed.py
```
验证新篇真的可检索（**dense 模式**，hybrid 按 RRF 名次排序、且默认再经 reranker 重排，都会给假阴性；dense 默认不重排、按余弦降序）：
```bash
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/notes_search.py "<新篇的核心论断>" --mode dense --min-score 0.62 --limit 5
```
（注意是 `--limit`，没有 `--top`。）

### 6. 汇报与入库后策展
给用户：归档的 md/docx 路径、本月手动深读篇数、索引撞键组数（非 0 时提示先跑
`PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/notes_index.py --fix-collisions`）；若 ingest 提示"索引里已有同文"，
说明这篇现已成为 keeper（自动浅读版被标 duplicate）。

入库后如需为这批论文打标签、归类项目或调整策展可见状态（不影响原始札记 `.md`），使用 `scripts/manage_library.py`：
```bash
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/manage_library.py tag <citekey> --add <tag...>
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/manage_library.py project <citekey> <project>
PYTHONPATH=. /Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12 scripts/manage_library.py status <citekey> --set active|muted|archived
```

此后可用 `scholar-notes` skill 按 role/highlights/tag/project 查这批新入库的文献；写论文取证用
`scholar-write` skill 按 citable/refutable/method 三轴调证据。

## 批量协议（多篇 PDF 一起精读）

Step 1 一条命令能同时 ingest 一批 PDF，但第 2–4 步（亲读→核验→写回）**必须逐 bundle 做**——
LLM/agent 一次只能扎实读一篇，混批读会互相串页/串数字。协议：

1. Step 1 批量 ingest，拿到全部 bundle 路径列表（打印里每篇一段，逐条记下）。
2. **对每个 bundle 循环**做第 2–4 步：亲读整本 PDF → 交叉核验草稿 → 写回该 bundle 的
   `close_reading_final`/`cross_check_report`、`status="final"`。一篇写完再开下一篇，
   不要并行开多个 PDF 同时读（上下文会话里容易读串）。
3. 全批都写成 `final` 后，**只需跑一次 `finalize`**（任取批内一个 bundle 路径即可）：
   `finalize` 是按月重建，会把当月目录下所有 `final` bundle 一并归档，不必每篇单独 finalize。
   跨月批次（同批 PDF 落在不同月）要对每个涉及的月各跑一次 finalize。
4. 汇报时给全批的篇数、跨月分布、索引撞键组数；哪几篇因元数据解析失败退化成 `anon*` 键要
   单独点出，方便事后 `--title` 重跑纠正。

## 回退协议（`draft_status` 为 `api_error` / `synth_failed` / `empty` —— 脚本轨缺失时）

脚本深读那一轨不可用（API 没钱、汇总步失败、或全部块通读失败），但**交叉核验不能丢**——改用**两个 subagent 对抗生成**，
一个 Opus 出稿、一个 Sonnet 对抗核验，二者对同一 PDF 互相制衡：

1. **并行 spawn 两个 subagent**（都能用 Read 工具读 PDF）：
   - **Opus 生成者**（`Agent`，model=`opus`）：亲读整本 PDF（20 页窗口读完），产出严格 `CloseReading` JSON 深读稿（分节 + 句级角色 tag：可引用证据/可反驳观点/方法论借鉴）。
   - **Sonnet 对抗者**（`Agent`，model=`sonnet`）：**独立**亲读同一 PDF，产出自己的深读稿；随后拿到 Opus 稿，逐条**质疑**每个数字/效应量/方向/方法主张，回 PDF 原文判真伪，列出分歧与纠错。
2. **主 agent（你）裁决合并**：以 PDF 亲证为准，把两稿收敛成一份 `close_reading_final`；两模型分歧处，回 PDF 定夺，胜出方进终稿。
3. `cross_check_report` 记录对抗过程：`{"corrected": [{"page": N, "note": "Opus 称 AUC=0.91，Sonnet 查 Table 2 为 0.87，PDF 亲证取 0.87"}], "added": [...], "verified_count": K, "adversarial": {"generator": "opus", "critic": "sonnet", "disagreements": M}}`。
4. 顶层 `one_line` 照填；`status="final"` → `finalize`。

> 要点：Opus 与 Sonnet **各自独立读 PDF**（不是让 Sonnet 只审 Opus 的字），这样对抗才有信息增益；
> 最终真值锚点始终是 PDF 原文，不是任一模型的说法。若只剩一个模型可用，退化为「单 subagent 生成 + 你亲读核验」。

## 硬规则
- **不得**只读摘要就精读；数字/结论必须 PDF 亲证。
- **不得**在没读到最后一页时断言草稿造假——先核对总页数（见第 2 步）。
- **不得**编造 PDF 里没有的引用、数据或结论。
- 跨系统对账以 **DOI** 为论文身份（citekey 是本库兜底键）。
- ingest 失败常见原因：PDF 是扫描件/加密（抽不出文本）——反馈用户换可选中文字的 PDF。
