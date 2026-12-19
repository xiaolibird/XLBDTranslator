# -*- coding: utf-8 -*-
"""给 2026-08-01 深读改造之前的 auto 存量精读补深度（reading_depth=unknown-legacy）。

背景见 `docs/decisions/legacy_closeread_backfill_2026-08.md`。一句话：auto 精读在
2026-08-01 前是「一次单跳、40k 字符预算」，实测平均只覆盖论文 56.6% 的页面
（全覆盖仅 19/263）；改造后分块深读 120k 覆盖 97.6%。库里 auto 有全文精读的 356 篇
中 **334 篇是改造前的产物**，平均 11.4 条可取证句，而深读那批是 56.1 条。
单篇 PoC 实测 6 → 76 条（12.7 倍），且旧札记 100% 缺「实验方法」节。

**为什么单独成脚本**，三个现成的都不行：
- `backfill_methods.py` 只扫 `notes_dir/manual` 的 bundle，这批全是 series=auto 没 bundle
  （也正是那次「实验方法回填 221 篇」一篇都没覆盖到它们的原因）；
- `backfill_notes.py --force` 是重做整月：重跑 Gmail/PubMed 抓取 + LLM 三态筛选，
  会改变库的构成，太重；
- `read_pdf.py regen` 按现有 bundle 重建札记，**不重读原文**。

**为什么做文本级手术而不是走 `ingest.run_ingest`**（这条是本脚本的核心设计）：
目标篇散在几十个月度札记里，而那些文件**总共含 1600+ 篇论文**。run_ingest → write_notes
是整篇重写，非目标篇要靠 `_rehydrate_close_readings` 从 md 回读，而它的 docstring 明说
「model/read_at/body_chars 等量尺字段 md 没存、回读后为默认值」——为了一百来篇让一千多篇
无辜论文丢掉量尺字段，且把整份文件置于「解析失败即静默丢数据」的风险下，代价不成比例。
它还会无条件走 `enrich_segments` + `resolve_citekeys`，带 citekey 抖动风险（代码注释
自陈「同 backfill_notes.run_month / read_pdf._rebuild_month 同源坑」），而改 citekey
必须扫派生物。所以这里只替换目标篇在 md 里的**精读节**，其余字节一个不动。

md 精读节的格式契约与 `notes._paper_section` 的渲染、`notes_index` 的行首正则三方一致
（`_SECTION_RE` / `_CLOSEREAD_RE` / `_CR_SECTION_RE` / `_TAG_LINE_RE`），渲染函数
`_render_closeread` 与 `_paper_section` 的精读分支逐行对齐，**改一处必须同步另一处**。

用法：
    PYTHONPATH=. python scripts/backfill_deepread.py scan
    PYTHONPATH=. python scripts/backfill_deepread.py run --citekey meng2021Mimicif   # 干跑
    PYTHONPATH=. python scripts/backfill_deepread.py run --citekey meng2021Mimicif --apply
    PYTHONPATH=. python scripts/backfill_deepread.py run --limit 10 --apply
    PYTHONPATH=. python scripts/backfill_deepread.py restore <备份目录>              # 回滚

**不带 `--apply` 就是干跑**：照常花 LLM 重读并打印新旧对比，但一个字节都不写盘。

`output/` 全部在 .gitignore 内（`git ls-files output/scholar_notes` 为空），**回滚不能靠
git**，所以每次写盘前把 md + sidecar 原件复制到
`output/scholar_notes/.backfill_deepread_backup/<时间戳>/`，`restore` 子命令可整批还原。

收尾（本脚本**不自动做**，改完看一眼再手动跑，避免半截状态被固化进派生物）：
    PYTHONPATH=. python scripts/notes_index.py        # 或 build_vault/index 的既有入口
    PYTHONPATH=. python scripts/notes_embed.py        # chunk id 内容寻址，自动删旧嵌新
"""
import argparse
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.scholar.settings import load_scholar_settings          # noqa: E402
from src.scholar.paths import repo_path                          # noqa: E402
from src.scholar.embed_store import INDEX_NAME                   # noqa: E402
from src.scholar.notes_index import _CLOSEREAD_RE, _SECTION_RE   # noqa: E402
from src.scholar.notes import _TAG_MARK                          # noqa: E402
from src.scholar._citekey_utils import render_tag_line           # noqa: E402
from src.scholar.schema import PaperMetadata, PaperSegment       # noqa: E402
from src.utils.logger import get_logger                          # noqa: E402

logger = get_logger("backfill_deepread")

LEDGER_NAME = "backfill_deepread_progress.json"
EXPAND_LEDGER_NAME = "backfill_expand_progress.json"   # --expand 批独立记账，见 _ledger_path

# 账本 schema 版本。**改动 reason 词汇的语义时必须 +1**——2026-09-04 那批改了 `no_output`
# 的含义却既没有版本戳也没有迁移，于是历史记录被拿新规则重新解释：全库 269 条 failed 里
# 127 条写于那次改动之前、连 `had_fulltext` 键都没有，新口径无法回答「它们当时到底拿没拿到
# 全文」，却全部躺在永久跳过集里（2026-09-05 对抗审计 Lens C）。当时那 35 篇是靠翻日志捞回来的，
# 不是靠账本。有了版本戳，至少能把「口径不同的旧记录」当场说出来，而不是静默沉淀。
#   1 = 2026-09-04 之前：只有 done/failed，reason 词汇未分暂时性/确定性
#   2 = 2026-09-04 起：classify_failure 四类 + had_fulltext
#   3 = 2026-09-05 起：新增 empty_with_fulltext（全文在手却零产出，暂时性）
LEDGER_SCHEMA_VERSION = 3
# 这些失败发生在「拿全文」之前，账本里本来就不带 had_fulltext——不是旧口径遗留
_NO_FULLTEXT_FIELD_REASONS = ("fewer:", "no_md", "write:")
BACKUP_DIR = ".backfill_deepread_backup"
TARGET_DEPTH = "unknown-legacy"
_FAIL_STREAK_STOP = 3   # 连续失败几篇就判通路级故障并中止（见 cmd_run 的熔断）
_EXPAND_FAIL_STREAK_STOP = 8   # expand 批抓不到全文是常态，阈值放宽（同上）


# ---------------- 目标集 ----------------

def _keepers(index: dict) -> List[dict]:
    """keeper 过滤，委托给 notes_index.iter_keepers（与 embed_store.chunks_from_index 同源）。

    此前这里与 embed_store 各手写一份同样的过滤；索引里同一 citekey 可多条（跨月重复），
    按 citekey 建字典会被 duplicate 覆盖、验收已两次读出反的结论——统一口径后别再第三次各写各的。
    撤稿条目仍在目标集内（本脚本不做撤稿处置；那是 lint/embed 的事）。
    """
    from src.scholar.notes_index import iter_keepers
    return list(iter_keepers(index, include_retracted=True))


def select_targets(index: dict, decision: str = "", tier: str = "",
                   expand: bool = False) -> List[dict]:
    """选目标篇目，可按 decision / priority_tier 收窄。两种口径由 `expand` 切换：

    - 默认（补深度）：reading_depth=unknown-legacy **且**做过全文精读的存量精读。
    - `expand=True`（扩大精读面）：**没**做过全文精读的（索引层：只有题录+摘要）。
      这批不是「读得浅」，而是月度 digest 只给当月 top-N 做全文精读、其余留在索引层的
      设计结果（见 closereading.close_read_segments 的 top_n）。把它们升格成全文精读
      是另一件事，所以走独立账本（EXPAND_LEDGER_NAME），免得两批的完成度互相污染
      —— `scan` 的分母靠账本兜底，混账本会让两边的数字都失真。

    两种口径**互斥**：expand 批目标篇 has_full_text_reading 恒为假，跑完变真，
    自然退出 expand 目标集；此后若还嫌读得浅，归默认口径管。
    """
    out = []
    for e in _keepers(index):
        if expand:
            if e.get("has_full_text_reading"):
                continue
        elif e.get("reading_depth") != TARGET_DEPTH or not e.get("has_full_text_reading"):
            continue
        if decision and e.get("decision") != decision:
            continue
        if tier and e.get("priority_tier") != tier:
            continue
        out.append(e)
    return out


# ---------------- 账本 ----------------

LLM_UNAVAILABLE_REASON = "llm_unavailable"
# 额外通道被熔断/额度抑制过、这次没拿到全文：**暂时性**失败——与 llm_unavailable 同待遇
#（计入连败、不进 deterministic_failures、重跑不跳过）。否则四通道默认打开后，一次 OpenAlex 抖动
# 就会让后面几百篇被记成 no_output 永久沉淀（2026-09-05 第 1 轮审计 R1-2.4）。
ROUTES_SUPPRESSED_REASON = "routes_suppressed"
# 全文**已经到手**却一条都没产出：不是「没正文可读」，是这一趟处理没成——模型返回不可解析、
# 抽取零命中之类。**暂时性**：2026-09-05 实测同型 3 篇加 --redo 重跑，成功 3 / 失败 0。
# 此前它们一律落进 no_output → deterministic_failures → 永久静默跳过（2026-09-05 对抗审计 Lens C）。
EMPTY_WITH_FULLTEXT_REASON = "empty_with_fulltext"
DEEP_FALLBACK_REASON = "deep_fallback"
TRANSIENT_REASON_PREFIXES = (LLM_UNAVAILABLE_REASON, ROUTES_SUPPRESSED_REASON,
                             EMPTY_WITH_FULLTEXT_REASON, DEEP_FALLBACK_REASON)


def classify_failure(cr_diag: dict, err) -> tuple:
    """把一次「没产出」归类成账本 reason，并回答「是不是模型侧挂了」。返回 (reason, llm_dead)。

    四类必须可分（见 docs/bugs/2026-09-04-quota-failure-looks-like-no-fulltext.md）：
      - `llm_unavailable:<原因>` 全文/摘要**已经到手**，是模型侧挂了（额度耗尽 / 429 限流 / 鉴权）。
        **暂时性**：额度一恢复原样重跑就成，绝不该沉淀进「待下载清单」等一个根本不需要的 PDF。
        必须计入连败——熔断存在的全部理由就是拦这个（2026-09-04 实测：额度耗尽后一路跑到底，
        把 65 篇烧成失败，其中 35 篇全文明明已经在手）。
      - `error:<异常类型>` 抛异常的其它故障，计入连败。
      - `routes_suppressed:<n>` 额外通道被熔断/额度抑制过且没拿到全文——**暂时性**，与 llm_unavailable
        同待遇（TRANSIENT_REASON_PREFIXES、重跑不跳过），但**不计连败**：四路是锦上添花，
        少了个额外渠道 ≠ 通路死了（第 2 轮审计 R2-1.2）。
      - `empty_with_fulltext` 全文已到手、却一条带 tag 的句子都没产出（模型返回不可解析、
        抽取零命中）。**暂时性**：`no_output` 的定义是「真没正文可读」，`had_fulltext=True`
        直接证伪它。此前这一类被判确定性、进永久跳过集，靠人记得加 `--redo` 才救得回来
        （2026-09-05 对抗审计 Lens C；账本里实测 4 条，重跑同型 3 篇 3/3 成功）。
        不计连败——通路是好的，是这一趟没读出东西。
      - `no_output` 真没正文可读（无 DOI / 闭源 / 四条通道全断），**确定性**失败；
        expand 批里它是常态，不计连败（否则熔断天天误跳）。
    """
    from src.scholar.closereading import is_llm_unavailable
    llm_dead = bool((cr_diag or {}).get("llm_unavailable")) or (err is not None and is_llm_unavailable(err))
    if llm_dead:
        detail = ((cr_diag or {}).get("llm_error") or (err and str(err)) or "")[:120]
        return "{}:{}".format(LLM_UNAVAILABLE_REASON, detail), True
    if err is not None:
        return "error:{}".format(type(err).__name__), True
    sup = (cr_diag or {}).get("routes_suppressed")
    if sup and not (cr_diag or {}).get("from_full_text"):
        # 四路里有路被熔断跳过 / 额度用完，这次没全文不等于「真没有」：暂时性、重跑不跳过，
        # 但 llm_dead=False——不计连败（四路被限流是「少了个额外渠道」，不是通路死了）。
        return "{}:{}".format(ROUTES_SUPPRESSED_REASON, sup), False
    if (cr_diag or {}).get("from_full_text"):
        # 全文到手却零产出：不许判确定性。no_output 的 docstring 写的是「真没正文可读」，
        # 这里正文明明在手——把它记成确定性等于让重跑永远跳过一篇本来能读成的论文。
        return EMPTY_WITH_FULLTEXT_REASON, False
    return "no_output", False


def counts_toward_streak(reason: str, expand: bool, err) -> bool:
    """这次失败要不要计入熔断连败。

    - `llm_unavailable`（模型侧挂了）**一律计入**——熔断存在的全部理由就是拦它。2026-09-04 实测：
      额度耗尽后一路跑到底把 65 篇烧成失败，其中 35 篇全文明明已经在手，
      正是因为额度耗尽走的是 catch 分支、`err` 恒为 None，被下面那条 expand 豁免吃掉了。
    - `routes_suppressed`（四路被熔断/额度抑制）**不计**：那是「少了个额外渠道」，不是通路死了——
      OpenAlex 抖一次不该把整批停掉（第 2 轮审计 R2-1.2）。
    - expand 批里「干净的 no_output」（真抓不到全文，`err is None`）**不计**：那是结构性缺口、
      是常态，计进去会让熔断在正常情况下不停误跳（实测头 29 篇挂 24 篇）。
    - 其余（抛异常的故障、补深度批的任何失败）都计。
    """
    if str(reason or "").startswith(ROUTES_SUPPRESSED_REASON):
        return False
    if str(reason or "").startswith(LLM_UNAVAILABLE_REASON):
        return True
    return not (expand and err is None)


def deterministic_failures(led: dict) -> set:
    """账本里**确定性**失败的 citekey 集合——expand 批重跑时跳过它们。

    `llm_unavailable` 不在其中：那是暂时性的，跳过等于让全文已到手的篇目永远留在待下载清单里。
    """
    out = set()
    for k, v in (led.get("failed") or {}).items():
        if not str((v or {}).get("reason") or "").startswith(TRANSIENT_REASON_PREFIXES):
            out.add(k)
    return out


def _ledger_path(notes_dir: Path, expand: bool = False) -> Path:
    return notes_dir / (EXPAND_LEDGER_NAME if expand else LEDGER_NAME)


def legacy_skipped(led: dict) -> set:
    """永久跳过集里**口径存疑**的那些：写于 schema v2 之前，连 `had_fulltext` 都没记，
    于是无从判断当初是「真没正文」还是「全文在手但那趟没读成」。

    不自动重试（那要烧 LLM 额度，得由人决定），但**必须说出来**——静默沉淀正是
    2026-09-04 那批 quota-failure 的成因。
    """
    out = set()
    for k, v in (led.get("failed") or {}).items():
        v = v or {}
        reason = str(v.get("reason") or "")
        if reason.startswith(TRANSIENT_REASON_PREFIXES):
            continue
        # 这三类现役写入本来就不记 had_fulltext（它们在拿到全文之前就失败了），
        # 把它们算成「旧口径」是可证伪的假话——真库里有 3 条 `write:` 与带 had_fulltext 的
        # v2 记录同一秒写下（2026-09-05 对抗审核 MAJOR-4）。
        if reason.startswith(_NO_FULLTEXT_FIELD_REASONS):
            continue
        if "had_fulltext" not in v:
            out.add(k)
    return out


def load_ledger(notes_dir: Path, expand: bool = False) -> dict:
    p = _ledger_path(notes_dir, expand)
    if not p.exists():
        return {"done": {}, "failed": {}, "schema_version": LEDGER_SCHEMA_VERSION}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            raise TypeError("顶层不是对象而是 {}".format(type(d).__name__))
        for k in ("done", "failed"):
            v = d.setdefault(k, {})
            # `setdefault` 不覆盖已存在的键，所以 `{"done": null}` 会静默漏过，
            # 之后 `set(led["done"])` 才在别处炸（压测 A2 MINOR）。这里当场判形状。
            if v is None:
                d[k] = {}
            elif not isinstance(v, dict):
                raise TypeError("{} 不是对象而是 {}".format(k, type(v).__name__))
        for ck, v in d["failed"].items():
            if v is not None and not isinstance(v, dict):
                raise TypeError("failed[{!r}] 不是对象而是 {}".format(ck, type(v).__name__))
    except Exception as e:
        raise RuntimeError("账本 {} 读取失败（{}）：拒绝继续，否则会重复消耗 LLM 额度并"
                           "重复改写札记。请先修复或删除它。".format(p, e))
    ver = d.get("schema_version")
    # 用 int 比较而不是 `!=`：jq/pandas 过一遍会把 3 变成 3.0，而 Python 里 3.0 == 3，
    # 版本闸会静默哑掉（压测 A3）。类型不对一律当「版本不明」。
    ver_ok = isinstance(ver, int) and not isinstance(ver, bool) and ver == LEDGER_SCHEMA_VERSION
    if not ver_ok:
        logger.warning(
            "  ⚠️ 账本 {} 是 schema v{}（当前 v{}）：reason 的语义在版本之间变过，"
            "旧记录正被拿新规则解释。".format(p.name, ver if ver is not None else "1(无戳)",
                                        LEDGER_SCHEMA_VERSION))
    # **与版本是否匹配无关**：只要还有口径存疑的条目躺在跳过集里，就每次都报。
    # 第一版只在 ver != V 时报，而 save_ledger 会无条件把戳刷成 v3——于是「跑一次 → 报一次 →
    # 戳变新 → 从此永远静默」，把持续可见的问题换成一次性提醒 + 一个内容不实的版本戳
    #（2026-09-05 对抗审核 MAJOR-3）。静默沉淀正是这条缺陷本身的成因，不能由修法再犯一次。
    stale = legacy_skipped(d)
    if stale:
        logger.warning(
            "  ⚠️ 账本 {} 里 {} 条在永久跳过集中但**口径存疑**（写于 had_fulltext 之前，"
            "无从判断当初是真没正文还是全文在手没读成）。要救回：加 --redo 并 --citekey 点名；"
            "确认不必救就删掉这些 failed 记录，本提醒随之消失。".format(p.name, len(stale)))
    return d


def save_ledger(notes_dir: Path, led: dict, expand: bool = False) -> None:
    # 写盘时打上版本戳与时间：下次语义再变时，读的人能当场知道口径对不对得上
    led = dict(led)
    led["schema_version"] = LEDGER_SCHEMA_VERSION
    led["generated_at"] = datetime.now().strftime("%Y%m%dT%H%M%S")
    dst = _ledger_path(notes_dir, expand)
    # tmp **必须带 pid**：固定名时两个进程共用同一路径，B 的 "w" 会截断 A 写到一半的内容、
    # 再 replace 成正式账本，而 A 的 fd 仍指着那个 inode 继续在高偏移写 → 账本变成带 NUL 空洞的
    # 垃圾、A 整批进度静默蒸发、下次 load 直接「拒绝继续」（压测 A6 实测 5.4MB 不可解析文件）。
    tmp = dst.with_name("{}.tmp-{}".format(dst.name, os.getpid()))
    # allow_nan=False：Infinity/NaN 原样写出的不是合法 JSON，账本会变成只有 Python 能读
    body = json.dumps(led, ensure_ascii=False, indent=1, allow_nan=False)
    try:
        # fsync tmp + fsync 父目录：只 write+replace 挡得住进程被杀，挡不住断电——
        # 那时 rename 可能先落盘而数据块没落，账本会变成截断文件（压测 A4）。
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(dst)
        dfd = os.open(str(dst.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except Exception:
        try:
            tmp.unlink()           # ENOSPC 时别留孤儿 tmp
        except OSError:
            pass
        raise


# ---------------- 段落重建 ----------------

_ABSTRACT_HEADING_RE = re.compile(r"^#{2,4} 摘要\s*$")
_ABSTRACT_PLACEHOLDER = "*摘要暂无*"
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _looks_cjk(text: str, ratio: float = 0.15) -> bool:
    """文本里 CJK 字符占非空白字符的比例超过 ratio 即视为中文译文（英文摘要偶含一两个汉字不算）。"""
    body = "".join(ch for ch in (text or "") if not ch.isspace())
    if not body:
        return False
    return len(_CJK_RE.findall(body)) / len(body) >= ratio


def abstract_from_note_md(notes_dir: Path, entry: dict) -> str:
    """从该篇所在月度 md 的 `### 摘要` 节回读摘要文本；找不到/占位/定位失败一律返回空串。

    为什么需要：`abstracts.json` 是入库时另存的旁路文件，全库只有 3 条；此前本脚本把它当
    唯一摘要源，全文一断就打「无全文也无摘要」零产出——而摘要明明就在每篇的 md 节下
    （2026-09-03 那批 148 个失败篇没有一篇走成摘要降级；见
    docs/bugs/2026-09-04-abstract-fallback-dead.md）。定位复用 _find_paper_span（note_line
    锚 + citekey 兜底），不新写解析。
    """
    nf = entry.get("note_file")
    ck = entry.get("citekey")
    if not nf or not ck or notes_dir is None:
        return ""
    md = Path(notes_dir) / nf
    try:
        lines = md.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    try:
        start, end = _find_paper_span(lines, ck, entry.get("note_line"))
    except (RuntimeError, TypeError, ValueError):     # 定位失败 / 坏索引里 note_line 不是 int
        return ""
    buf: List[str] = []
    grabbing = False
    for ln in lines[start + 1:end]:
        if _ABSTRACT_HEADING_RE.match(ln):
            grabbing = True
            continue
        if grabbing:
            # 摘要节到下一个标题 / 精读分节 / 篇末分隔线（`---`）为止
            if ln.startswith(("#", "**【", "---")) or _CLOSEREAD_RE.match(ln):
                break
            buf.append(ln)
    text = "\n".join(buf).strip()
    if not text or text == _ABSTRACT_PLACEHOLDER:
        return ""
    return text


def abstract_source_dir(notes_dir, accept_abstract: bool):
    """摘要级降级的**来源目录**：只有收货方会接受摘要级产出时才供给。

    关着时返回 None，`segment_from_entry` 就不回读 md 的「### 摘要」节，`close_read`
    立刻 return None、零 LLM。若照传 notes_dir，模型会读完整份摘要再被下面那道闸
    原样丢弃——比不供给还贵。守卫：test_abstract_source_dir_is_gated_by_accept_abstract。
    """
    return notes_dir if (accept_abstract and notes_dir) else None


def segment_from_entry(entry: dict, sid: int, abstracts: Optional[Dict[str, str]] = None,
                       notes_dir: Optional[Path] = None) -> PaperSegment:
    """索引条目 → PaperSegment（**只为重读用**，不参与元数据增强）。

    刻意不调 enrich_segments / resolve_citekeys：本脚本沿用索引里已有的 citekey 与
    元数据，绝不让重读这件事把身份键搅动了（见模块 docstring）。

    摘要来源两级：abstracts.json（旁路文件，仅 3 条）→ 该篇 md 的 `### 摘要` 节
    （notes_dir 非空时）。全文抓不到时 close_read 靠它降级成摘要级精读，而不是零产出。
    ⚠️ **notes_dir 由 cmd_run 经 abstract_source_dir 决定，默认是 None**：两条批次默认
    都不收摘要级，供给了也只会被 cmd_run 那道闸丢弃、白烧一次 LLM。加 --accept-abstract
    才既供给又收货（且只对本来就没有全文精读的篇目）。
    """
    # 摘要挂在 PaperSegment.original_abstract 上，**不在 PaperMetadata**（它没有
    # abstract 字段；pydantic 会静默吞掉这个未知入参，直到读取时才 AttributeError）。
    abstract = ((abstracts or {}).get(entry.get("citekey") or "", "") or "").strip()
    translated = ""
    if not abstract and notes_dir is not None:
        md_abs = abstract_from_note_md(notes_dir, entry)
        # md 里落的是 `translated_abstract or original_abstract`：有译文的月份读到的是中文译文。
        # 译文**不能**冒充 original_abstract——close_read 用 original_abstract 做数字回查对照，
        # 拿一段未校验的 LLM 译文给另一段背书正是 closereading 明文禁止的（第 1 轮审计 A7/压测 S3）。
        # 含 CJK 的当译文挂 translated_abstract，original_abstract 留空 → 对照退回喂读正文本身（设计内兜底）。
        if _looks_cjk(md_abs):
            translated = md_abs
        else:
            abstract = md_abs
    # paper_id 用真实 id（标题 + 前三作者的 md5，与入库时同一算法），**不要**用本轮序号：
    # closereading 把抓到的 PDF 落在 output/scholar_pdfs/<paper_id[:16]>.pdf，此前用序号时每轮都写
    # 成 1.pdf、2.pdf… 互相覆盖，事后找不回这篇用的是哪份 PDF，原文截图也就无从谈起。
    from src.scholar.academic_search import _generate_paper_id
    pid = _generate_paper_id(entry.get("title") or "", list(entry.get("authors") or []))
    meta = PaperMetadata(
        paper_id=pid,
        title=entry.get("title") or "",
        authors=list(entry.get("authors") or []),
        url=entry.get("url") or "",
        doi=entry.get("doi") or "",
        arxiv_id=entry.get("arxiv_id") or "",
        journal=entry.get("journal") or "",
    )
    seg = PaperSegment(segment_id=sid, paper_id=pid, metadata=meta,
                       original_abstract=abstract, translated_abstract=translated)
    seg.priority_score = entry.get("priority_score") or 1.0
    return seg


def deep_read_local_pdf(seg: PaperSegment, pdf: Path, proc, llm, model: str,
                        diag: Optional[dict] = None):
    """用**本地** PDF 走深读，绕开 OA 解析与下载。返回 CloseReading 或 None。

    为什么需要这条通道：`close_read_one` 的全文来源只有两个——`resolve_oa_pdf` 给的
    pdf_url，或 Europe PMC 的 XML；出版商站点（Thieme/Springer/PLOS/HAL 等）对机器人
    403 时两条都断，而 `download_pdf` **每次强制重下、不复用已存在文件**，所以把 PDF
    手工丢进 `output/scholar_pdfs/` 也接不上。更要命的是本库 `abstracts.json` 只收录
    3 篇，全文一断就连降级用的摘要都是空的 —— 精读必然零产出（8 篇 `no_output` 全是
    这个机制，不是精读质量问题）。

    刻意复用 `deep_close_read` + `verify_citable_numbers` 这两个原装件，只把「怎么拿到
    正文」换掉：分块策略、提示词、数字回查闸全部与自动链路逐字一致，人工补的 PDF 不能
    享受另一套（更松的）标准。
    """
    from src.scholar.closereading import (AUTO_PAGE_MAX_CHARS, _pdf_text_ex, _set_truncation_causes,
                                          deep_close_read, read_tail_appendix, verify_citable_numbers)
    ex = _pdf_text_ex(pdf, max_chars=proc.closeread_max_chars, page_max_chars=AUTO_PAGE_MAX_CHARS)
    text, raw = ex.text, ex.raw_chars
    if not text.strip():
        logger.warning("  本地 PDF 抽不出文字层（可能是扫描件）：{}".format(pdf.name))
        return None
    if diag is not None:
        diag["from_full_text"] = True
        diag["source"] = "local-pdf"
    cr = deep_close_read(seg, text, proc.research_interests, llm, model=model,
                         source="local-pdf", from_full_text=True,
                         max_chunks=proc.closeread_max_chunks, diag=diag)
    if cr is None:
        return None
    cr.body_chars = len(text)
    cr.body_chars_raw = raw
    cr.truncated = (raw is not None and raw > len(text))
    _set_truncation_causes(cr, ex)
    # 两轮读第二轮：与自动链路同一个实现、同一份预算设置（人工补的 PDF 不享受另一套标准）
    verify_text = text
    tail_max = int(getattr(proc, "closeread_tail_max_chars", 0) or 0)
    if ex.tail and tail_max > 0:
        try:                                     # 第二轮是加法，异常不许拖垮第一轮结果
            fed = read_tail_appendix(cr, seg, ex.tail, proc.research_interests, llm, model,
                                     max_chars=tail_max,
                                     max_chunks=int(getattr(proc, "closeread_tail_max_chunks", 4) or 4),
                                     source="local-pdf", diag=diag)
        except Exception as e:                   # noqa: BLE001
            logger.warning("  ⚠️ 两轮读第二轮异常，保留第一轮结果：{}".format(e))
            if diag is not None:
                diag["tail_failed"] = "{}: {}".format(type(e).__name__, str(e)[:120])
            fed = ""
        cr.tail_chars = len(fed) if fed else None
        if fed:
            verify_text = text + "\n" + fed      # 对照源只加真正喂进第二轮的尾段
    verify_citable_numbers(cr, verify_text, seg.paper_id[:8])
    return cr


_TITLE_MATCH_MIN = 0.6      # 首页标题词重合到几成才认（实测正确配对普遍 100%）
# 反向覆盖与实词下限：与 fulltext.route_arxiv_title 同一套判据（那份第 1 轮已修，这是第三份副本）。
# 单向覆盖对短标题恒为 1.0——一篇包含了本标题全部实词的长综述会被当成本篇的 PDF 认下来。
_TITLE_MATCH_BACK_MIN = 0.25   # PDF 首页实词被本标题覆盖的比例下限（首页含作者/机构/摘要，故比 fulltext 宽）
_TITLE_MIN_TOKENS = 4          # 实词少于这个数就不做词面匹配
_PDF_HEAD_CACHE: Dict[str, set] = {}


def _title_tokens(text: str) -> set:
    import re
    return set(re.findall(r"[a-z]{4,}", (text or "").lower()))


def find_local_pdf(pdf_dir: Optional[Path], entry: dict) -> Optional[Path]:
    """在 --pdf-dir 里找手工下载的 PDF。先按文件名认，认不出就**读首页按标题认**。

    文件名这条认 `<citekey>.pdf`、DOI（`/` 换 `_` 或 `-`，或只留后半段）、arXiv 编号。
    但真实下载几乎都是浏览器给的默认名——实测 6 个文件里只有 2 个恰好等于 DOI 后半段，
    其余是 `10262_The_Illusion_of_Generali.pdf`、`786a7b62-c8b8-...pdf`、`Fekih  et al.pdf`
    这种。与其要求用户改名（每批都得改，还容易改错配错篇），不如让工具读第一页去认：
    实测这 6 个文件的首页标题词重合度**全部 100%**，判据比文件名可靠得多。

    只在文件名匹配失败时才读 PDF，且每个文件只读一次（缓存），所以批量跑时开销可忽略。
    """
    if not pdf_dir or not pdf_dir.is_dir():
        return None
    pdfs = sorted(p for p in pdf_dir.iterdir() if p.suffix.lower() == ".pdf")
    if not pdfs:
        return None

    cands = {(entry.get("citekey") or "").lower()}
    doi = (entry.get("doi") or "").lower()
    if doi:
        cands |= {doi.replace("/", "_"), doi.replace("/", "-"), doi.split("/")[-1]}
    ax = (entry.get("arxiv_id") or "").lower()
    if ax:
        cands |= {ax, "arxiv" + ax, ax.replace(".", "_")}
    cands.discard("")
    for p in pdfs:
        if p.stem.lower() in cands:
            return p

    want = _title_tokens(entry.get("title") or "")
    if len(want) < _TITLE_MIN_TOKENS:      # 标题太短，词面匹配不可靠，宁可不认
        return None
    from src.scholar.closereading import _pdf_text_with_stats
    best, best_score = None, 0.0
    for p in pdfs:
        key = str(p)
        if key not in _PDF_HEAD_CACHE:
            try:
                head, _ = _pdf_text_with_stats(p, max_chars=1500, page_max_chars=1500)
            except Exception:              # noqa: BLE001  坏 PDF 不该拖垮整批
                head = ""
            _PDF_HEAD_CACHE[key] = _title_tokens(head[:900])
        head_tokens = _PDF_HEAD_CACHE[key]
        if not head_tokens:
            continue
        hit = len(want & head_tokens)
        # **双向**覆盖：只算 hit/len(want) 的话，一篇把本标题所有实词都包含进去的长综述会拿到
        # 1.0，于是把**别篇论文的 PDF** 当成这篇的全文精读进库（fulltext 那份副本第 1 轮已修，
        # 这是第三份副本，2026-09-04 第 3 轮压测 CONFIRMED）。反向覆盖挡的正是「被包含」。
        score = hit / len(want)
        back = hit / len(head_tokens)
        if score > best_score and back >= _TITLE_MATCH_BACK_MIN:
            best, best_score = p, score
    if best is not None and best_score >= _TITLE_MATCH_MIN:
        logger.info("  按首页标题认出 {} → {}（重合 {:.0%}）".format(
            best.name, entry.get("citekey"), best_score))
        return best
    return None


# ---------------- md 渲染 / 手术 ----------------

def _render_closeread(cr, level: int = 2) -> List[str]:
    """渲染精读节的 md 行。**与 notes._paper_section 的精读分支逐行对齐**，改一处同步两处。

    level=2（聚合札记每篇一节）时精读节是 `###`，与 _CLOSEREAD_RE 的锚定一致。
    """
    sub = "#" * (level + 1)
    label = "全文精读" if cr.from_full_text else "精读（仅摘要降级）"
    src = " · 来源 `{}`".format(cr.source) if cr.source else ""
    out = ["{} {}{}".format(sub, label, src), ""]
    for sec in cr.sections:
        out.append("**【{}】**".format(sec.heading))
        for st in sec.sentences:
            out.append(render_tag_line(st.tag, st.text, getattr(st, "page", None)))
        out.append("")
    return out


def _find_paper_span(lines: List[str], citekey: str, note_line: Optional[int]
                     ) -> Tuple[int, int]:
    """定位某篇在 md 里的行区间 [start, end)。

    优先用索引里的 note_line（1-based，`_locate_headings` 与 `parse_note_md` 同用
    `_SECTION_RE` 扫同一份文件，行号可直接对齐）——同 citekey 出现多次时（近重复文献
    各自精读）按 citekey 找会认错节，note_line 才是唯一无歧义的锚。
    """
    start = None
    if note_line and 1 <= note_line <= len(lines):
        m = _SECTION_RE.match(lines[note_line - 1])
        if m and m.group(4) == citekey:
            start = note_line - 1
    if start is None:
        hits = [i for i, ln in enumerate(lines)
                if (_SECTION_RE.match(ln) or None) and _SECTION_RE.match(ln).group(4) == citekey]
        if len(hits) != 1:
            raise RuntimeError(
                "定位失败：note_line={} 对不上，且按 citekey `{}` 在 md 里找到 {} 处标题"
                "（0 处=已改名/已删，多处=近重复文献各自成节）。拒绝盲改。"
                .format(note_line, citekey, len(hits)))
        start = hits[0]
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if _SECTION_RE.match(lines[j]) or lines[j].startswith("# "):
            end = j
            break
    return start, end


def replace_closeread(md_text: str, citekey: str, note_line: Optional[int],
                      new_lines: List[str]) -> Tuple[str, int, int]:
    """把某篇的精读节整段换成 new_lines。返回 (新全文, 旧节行数, 新节行数)。

    只动这一节：篇内的标题/裁决/摘要、以及**其余所有论文**的字节一律不碰。
    找不到既有精读节时插在该篇末尾。**`--expand` 批走的就是这条**（它的目标集恰恰是
    「没做过全文精读」的索引层篇目，篇内本来就没有精读节），所以这条分支不是罕见兜底而是
    主路径之一——插入点必须退到 `build_digest_note` 每篇后追加的那条 `---` **之前**，
    否则精读节会落在本篇分隔线之后，与 `notes._paper_section` 的规范排布（精读节在前、
    `---` 在后）相反，并原样带进 vault 单篇页（2026-09-04 第 5 轮终审 CONFIRMED）。
    """
    lines = md_text.splitlines()
    start, end = _find_paper_span(lines, citekey, note_line)

    cr_start = None
    for j in range(start + 1, end):
        if _CLOSEREAD_RE.match(lines[j]):
            cr_start = j
            break
    if cr_start is None:
        insert_at = end
        while insert_at > start + 1 and (not lines[insert_at - 1].strip()
                                         or lines[insert_at - 1].rstrip() == "---"):
            insert_at -= 1
        merged = lines[:insert_at] + [""] + new_lines + lines[insert_at:]
        return "\n".join(merged) + "\n", 0, len(new_lines)

    # 精读节的**终点**：先取硬边界（下一个标题，或篇末分隔线 `---`——build_digest_note 每篇后都
    # 追加一条），再在硬边界内退到**最后一行机器生成的精读内容**为止。
    # 只认标题、且一路吃到边界的话，精读节与下一篇之间的一切都会被整段替换掉——那条 `---`、
    # 以及人手写在篇末的批注（2026-09-04 第 3 轮压测 CONFIRMED，与本函数 docstring
    # 「只动这一节」相悖）。精读内容只有两种形态：`**【小节名】**` 与 `- ` 开头的句级标记行
    # （notes._paper_section / _render_closeread 的唯一输出形态），其余一律视为外来内容、原样留下。
    hard_end = end
    for k in range(cr_start + 1, end):
        ln = lines[k]
        if ln.startswith(("### ", "## ", "# ")) or ln.rstrip() == "---":
            hard_end = k
            break
    cr_end = cr_start + 1
    for k in range(cr_start + 1, hard_end):
        if lines[k].startswith("**【") or lines[k].startswith("- "):
            cr_end = k + 1
    old_n = cr_end - cr_start
    merged = lines[:cr_start] + new_lines + lines[cr_end:]
    return "\n".join(merged) + "\n", old_n, len(new_lines)


# ---------------- sidecar ----------------

def sidecar_path(notes_dir: Path, note_file: str) -> Path:
    return notes_dir / (Path(note_file).stem + ".index.json")


def update_sidecar(path: Path, citekey: str, cr) -> str:
    """同步 sidecar 的量尺字段。返回一行人读说明（未改动/已更新/无 sidecar）。

    83 篇 md 里只有 40 篇有 sidecar，其余走 notes_index 的 md-parse 分支——那条路
    highlights 直接从 md 解析，改完 md 就够了。有 sidecar 时也分两种：
    条目**没有** `highlights` 字段的（v1/v2 老 sidecar，本批 19/21 属此）由
    notes_index 从 md 回填，同样不用管；只有含 highlights 的新 sidecar 必须一并更新，
    否则索引会「直接沿用 sidecar、不触碰 md」，md 改了而库里纹丝不动。

    `reading_depth` 一律显式写入：notes_index 只在条目**缺**该字段时才推断
    （auto + has_full_text_reading → 'unknown-legacy'），显式写了才不会被打回原形。
    """
    if not path.exists():
        return "无 sidecar（走 md-parse，无需同步）"
    d = json.loads(path.read_text(encoding="utf-8"))
    hit = None
    for e in d.get("papers") or []:
        if isinstance(e, dict) and e.get("citekey") == citekey:
            hit = e
            break
    if hit is None:
        return "⚠️ sidecar 里没有 {}（跳过，md 已改）".format(citekey)

    hit["has_full_text_reading"] = bool(cr.from_full_text)
    if cr.source:
        hit["reading_source"] = cr.source
    hit["reading_depth"] = getattr(cr, "reading_depth", None) or "chunked"
    for f in ("body_chars", "body_chars_raw", "truncated",
              "truncated_by_total_cap", "truncated_by_page_cap", "tail_chars"):
        v = getattr(cr, f, None)
        if v is not None:
            hit[{"body_chars": "fulltext_chars",
                 "body_chars_raw": "fulltext_chars_raw",
                 "truncated": "fulltext_truncated",
                 # 成因拆开（2026-09-05）：与 _citekey_utils.entry_from_segment 同一组键名
                 "truncated_by_total_cap": "fulltext_truncated_by_total_cap",
                 "truncated_by_page_cap": "fulltext_truncated_by_page_cap",
                 "tail_chars": "fulltext_tail_chars"}[f]] = v
    note = "sidecar 量尺已更新"
    if "highlights" in hit:
        from src.scholar._citekey_utils import _collect_highlights
        # 元组顺序是 (heading, tag, text[, page])——不是 (heading, text, tag)。
        triples = [(sec.heading, st.tag, st.text, getattr(st, "page", None))
                   for sec in cr.sections for st in sec.sentences]
        try:
            hl, tc = _collect_highlights(triples)
            hit["highlights"], hit["tag_counts"] = hl, tc
            note += " + highlights 同步"
        except Exception as e:                        # noqa: BLE001
            raise RuntimeError(
                "sidecar 含 highlights 但同步失败（{}）：不能只改 md——notes_index 会"
                "直接沿用 sidecar 的旧 highlights，导致 md 与库不一致。".format(e))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return note


# ---------------- 备份 ----------------

def backup_files(notes_dir: Path, stamp: str, paths: List[Path]) -> Path:
    """把 paths 复制进 `.backfill_deepread_backup/<stamp>/`；**已存在的同名文件绝不覆盖**。

    为什么不覆盖：一次 run 里同一份月度 md 会被改很多次（一篇一改），而 `stamp` 在循环外只算
    一次。若照抄覆盖，第 2 篇写盘前的「备份」存的就已经是**第 1 篇改完之后**的 md，原件当场丢失；
    `restore` 恢复出来的是一个混合态（第 1 篇的新精读 + 其余篇的旧内容），还会报告成功。
    第一份进来的才是这次 run 的原件，后来的一律跳过（2026-09-04 第 3 轮压测判 BLOCKER）。
    """
    dst = notes_dir / BACKUP_DIR / stamp
    dst.mkdir(parents=True, exist_ok=True)
    for p in paths:
        if p.exists() and not (dst / p.name).exists():
            shutil.copy2(p, dst / p.name)
    return dst


def cmd_restore(notes_dir: Path, src: str) -> int:
    d = Path(src)
    if not d.is_absolute():
        d = notes_dir / BACKUP_DIR / src
    if not d.is_dir():
        print("备份目录不存在：{}".format(d), file=sys.stderr)
        return 2
    n = 0
    for f in sorted(d.iterdir()):
        if f.is_file():
            shutil.copy2(f, notes_dir / f.name)
            n += 1
            print("  还原 {}".format(f.name), flush=True)
    print("已从 {} 还原 {} 个文件。记得重跑索引与向量库同步。".format(d, n), flush=True)
    return 0


# ---------------- 子命令 ----------------

def cmd_scan(notes_dir: Path, index: dict, expand: bool = False) -> int:
    import collections
    led = load_ledger(notes_dir, expand)
    # 一律扣掉账本已完成的：无 sidecar 的札记里 reading_depth 写不回去（md 没有字段承载
    # 它，notes_index 会按老规则推回 unknown-legacy），只看索引的话已重跑过的会永远赖在
    # 目标集里，scan 的数字就永远失真（实测 99 篇跑完后仍有 65 篇顶着旧标签）。
    # **账本才是「跑没跑过」的真相源**，这个标签不是。
    done = led["done"]
    all_t = [e for e in select_targets(index, expand=expand) if e.get("citekey") not in done]
    print(("索引层（无全文精读）、账本未完成：{1} 篇" if expand
           else "reading_depth={0} 且做过全文精读、账本未完成：{1} 篇").format(
        TARGET_DEPTH, len(all_t)), flush=True)
    print("  已完成（账本）：{}   失败：{}".format(len(done), len(led["failed"])), flush=True)
    for label, kw in (("INCLUDE", {"decision": "INCLUDE"}),
                      ("tier=high", {"tier": "high"}),
                      ("INCLUDE+high", {"decision": "INCLUDE", "tier": "high"})):
        sub = [e for e in select_targets(index, expand=expand, **kw)
               if e.get("citekey") not in done]
        print("  {:<14} 待跑 {} 篇".format(label, len(sub)), flush=True)
    hl = [len(e.get("highlights") or []) for e in all_t]
    print("  现有可取证句：合计 {}，平均 {:.1f}".format(sum(hl), sum(hl) / len(hl) if hl else 0), flush=True)
    print("  涉及札记文件：{} 个".format(len(collections.Counter(e.get("note_file") for e in all_t))), flush=True)
    if expand:
        # expand 批 reading_source 恒空，看来源分布没意义；真正决定成败的是有没有可解析的
        # 标识——两者皆无时 resolve_oa_pdf 无从下手，几乎必然 no_output（那才是待下载的）。
        n_doi = sum(1 for e in all_t if e.get("doi"))
        n_ax = sum(1 for e in all_t if e.get("arxiv_id"))
        n_none = sum(1 for e in all_t if not e.get("doi") and not e.get("arxiv_id"))
        print("  可解析标识：有 DOI {} / 有 arXiv {} / 两者皆无 {}（后者多半抓不到全文）"
              .format(n_doi, n_ax, n_none), flush=True)
    else:
        print("  来源分布：{}".format(
            collections.Counter(e.get("reading_source") for e in all_t).most_common()), flush=True)
    return 0


def _save_ledger_or_shout(notes_dir: Path, led: dict, expand: bool, ck: str, bdir) -> bool:
    """保存账本；失败时**大声说清后果与恢复路径**，绝不静默。

    这一步失败是最贵的一种：此时该篇的 md/sidecar **已经改写完**（LLM 额度已经烧掉），
    账本却没记上——下一轮会把它当没跑过重跑一遍，钱花两次，而这正是账本存在的理由
    （2026-09-05 压测 A4：ENOSPC 时 OSError 直接从 cmd_run 冒出去，连一句提示都没有）。
    返回 True/False 让调用方决定是否继续；不抛，免得把后面篇目的进度也一起带走。
    """
    try:
        save_ledger(notes_dir, led, expand)
        return True
    except Exception as e:                                # noqa: BLE001
        logger.error("⛔ 账本写入失败（{}）：{} 的 md/sidecar **已经改完**，但进度没记上。", e, ck)
        logger.error("   下一轮会把它当没跑过重跑一遍（再烧一次 LLM 额度）。")
        logger.error("   立刻处理：① 腾出磁盘空间/修好权限后重跑本命令（它会跳过已完成的）；")
        logger.error("   ② 若要回退这一篇：{} 下有原件，用 `backfill_deepread.py restore` 还原。",
                     bdir)
        return False


def _attach_shots_best_effort(notes_dir: Path, settings, led: dict, touched: dict,
                              cache: Optional[dict] = None) -> None:
    """给本轮改写过精读节的 md 补原文截图（逐句出处 + 整页 + 图表）。best-effort：失败只告警。

    每篇写盘后立刻调用（不等整批收尾）：熔断中止、被 kill 都不会留下没图或旧图残留的篇目。
    cache 在同一批内复用向量函数，只探活一次。

    文本手术只替换到最后一句证据，上一轮插在句后的截图行与「原文页面」块会残留——这里对本轮
    改写过的论文一律先清后插（找不到 PDF 的也清，旧图对不上新句子）；同一份 md 里没改写的论文
    只在找得到 PDF 时才补，找不到就原样不动。
    """
    try:
        from src.scholar.notes import attach_shots_to_md
        from src.scholar.embeddings import passage_embed_fn
        cache = {} if cache is None else cache
        if "embed" not in cache:
            cache["embed"] = passage_embed_fn(settings.llm)
        embed = cache["embed"]
        done = led.get("done") or {}
        pdf_for = lambda ck: (done.get(ck) or {}).get("pdf")        # noqa: E731
        n = 0
        for name, cks in touched.items():
            md = notes_dir / (name or "")
            if not md.is_file():
                continue
            rep = attach_shots_to_md(md, pdf_for, notes_dir, embed_fn=embed, strip_if_no_shots=set(cks))
            n += rep["passages"]
        print("   🖼 原文截图：逐句出处 {} 句".format(n), flush=True)
    except Exception as e:                                          # noqa: BLE001
        print("   ⚠️ 原文截图失败（不影响本轮精读写回）：{}: {}".format(type(e).__name__, e), flush=True)


def cmd_run(args, settings, notes_dir: Path, index: dict) -> int:
    expand = bool(getattr(args, "expand", False))
    accept_abstract = bool(getattr(args, "accept_abstract", False))
    targets = select_targets(index, args.decision, args.tier, expand=expand)
    if args.citekey:
        want = set(args.citekey)
        targets = [e for e in targets if e.get("citekey") in want]
        missing = want - {e.get("citekey") for e in targets}
        if missing and not expand:
            extra = [
                e for e in _keepers(index)
                if e.get("citekey") in missing
                and e.get("has_full_text_reading")
                and e.get("reading_depth") == "single-call"
                and (not args.decision or e.get("decision") == args.decision)
                and (not args.tier or e.get("priority_tier") == args.tier)
            ]
            targets.extend(extra)
            missing = want - {e.get("citekey") for e in targets}
        if missing:
            print("这些 citekey 不在目标集里（可能已重跑过、非 legacy/single-call、被 --decision/--tier/--expand 过滤或非 keeper）：{}".format(
                sorted(missing)), file=sys.stderr)
            if not targets:
                return 2
    led = load_ledger(notes_dir, expand)
    if getattr(args, "only_failed", False):
        # 失败过的多半是全文抓不到（本库 abstracts.json 只有 3 篇，全文一断就零产出），
        # 补了 PDF 再来一轮才有意义；已成功的不动。
        targets = [e for e in targets if e.get("citekey") in led["failed"]]
        if not targets:
            print("账本里没有失败条目。", file=sys.stderr)
            return 1
    elif not args.redo:
        skip = set(led["done"])
        if expand:
            # expand 批的失败几乎全是「这篇根本没 OA 全文」——确定性的，重跑必然再挂。
            # 不跳过的话，熔断一停、重跑就从同一批必挂篇重新开始，8 连败立刻再停，
            # 整批永远推不过去。它们该沉淀成待下载清单（--only-failed 配 --pdf-dir 补），
            # 而不是挡在队首。补深度那批不这么做：那批失败多是抓取抖动，值得原样重试。
            # **但 llm_unavailable 不在此列**：那类是暂时性的（额度耗尽/限流），全文往往已经
            # 到手，额度一恢复重跑就成——把它跳过等于让它永远留在待下载清单里等一个不需要的
            # PDF（2026-09-04 实测 35 篇，见 docs/bugs/2026-09-04-quota-failure-looks-like-no-fulltext.md）。
            skip |= deterministic_failures(led)
        targets = [e for e in targets if e.get("citekey") not in skip]
    if args.limit:
        targets = targets[: args.limit]
    if not targets:
        print("没有待处理的论文。", file=sys.stderr)
        return 1

    print("待处理 {} 篇{}：".format(len(targets), "" if args.apply else "（**干跑**，不写盘）"), flush=True)
    for e in targets:
        print("   {:<28} 现有 {:>3} 条 | {}".format(
            e["citekey"], len(e.get("highlights") or []), (e.get("title") or "")[:52]))

    abstracts = {}
    ab_path = notes_dir / "abstracts.json"
    if ab_path.exists():
        try:
            abstracts = json.loads(ab_path.read_text(encoding="utf-8"))
        except Exception:
            abstracts = {}

    from src.scholar.closereading import close_read_segments
    from src.scholar.llm_client import LLMClient
    proc = settings.processing
    pdf_dir = Path(args.pdf_dir).expanduser() if getattr(args, "pdf_dir", "") else None
    if pdf_dir and not pdf_dir.is_dir():
        print("--pdf-dir 不是目录：{}".format(pdf_dir), file=sys.stderr)
        return 2
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    ok = fail = 0
    shot_cache: dict = {}   # 同批复用截图用的向量函数          # 本轮改写过精读节的 md → citekey，收尾补原文截图
    streak = 0          # 连续失败计数——限流/欠费是通路级故障，见下方熔断

    for n, entry in enumerate(targets, start=1):
        ck = entry["citekey"]
        print("\n[{}/{}] {} …".format(n, len(targets), ck), flush=True)
        # 只有**收货方会接受**摘要级产出时才供给摘要。不然 close_read 会照常花一次 LLM 读完摘要，
        # 再被下面那道闸原样丢弃——比不供给还贵（不供给时 close_read 立刻 return None，零成本）。
        # 2026-09-04 第 4 轮审计 CONFIRMED：台账说「补深度批现在能降级成摘要级」是**假的**——
        # 补深度批的目标集本就限定 has_full_text_reading=True，摘要级 100% 会被拒收。
        seg = segment_from_entry(entry, n, abstracts,
                                 notes_dir=abstract_source_dir(notes_dir, accept_abstract))
        if (seg.original_abstract or seg.translated_abstract) and not ((abstracts or {}).get(ck) or "").strip():
            print("   ℹ️ 摘要取自该篇 md 节（abstracts.json 无此条，{}），全文抓不到时降级成摘要级"
                  .format("是中文译文、不用于数字回查" if seg.translated_abstract else "英文原摘要"), flush=True)
        llm = LLMClient(settings.llm)
        local = find_local_pdf(pdf_dir, entry)
        err = None
        cr_diag = {}
        _batch_diag = {}
        try:
            if local is not None:
                print("   📄 用本地 PDF：{}".format(local.name), flush=True)
                seg.close_reading = deep_read_local_pdf(
                    seg, local, proc, llm,
                    settings.llm.closeread_model or settings.llm.model, diag=cr_diag)
                done = 1 if seg.close_reading else 0
            else:
                done = close_read_segments(
                    [seg], proc.research_interests, llm, top_n=1,
                    email=proc.zotero_email or proc.external_email or "",
                    model=(settings.llm.closeread_model or settings.llm.model),
                    scratch_dir=Path("output/scholar_pdfs"),
                    deep=proc.closeread_deep, max_chars=proc.closeread_max_chars,
                    max_chunks=proc.closeread_max_chunks,
                    tail_max_chars=getattr(proc, "closeread_tail_max_chars", 0),
                    tail_max_chunks=getattr(proc, "closeread_tail_max_chunks", 4),
                    extra_routes=getattr(proc, "fulltext_extra_routes", False),
                    route_delay=getattr(proc, "fulltext_route_delay", 0.0),
                    extra_max_per_batch=getattr(proc, "fulltext_extra_max_per_batch", 80),
                    host_breaker_failures=getattr(proc, "fulltext_host_breaker_failures", 3),
                    diag=_batch_diag)
                cr_diag.update(_batch_diag.get(seg.paper_id) or {})
        except Exception as e:                        # noqa: BLE001
            logger.warning("  重读异常：{}".format(e))
            err = e
            done = 0
        finally:
            llm.close()

        cr = seg.close_reading
        # 与 old_n 同口径：old_n 来自索引的 highlights，那里**只收带 role tag 的句子**
        # （_collect_highlights 丢弃无 tag 与映射为 None 的）。早先这里数的是全部句子，
        # 两个口径对比，让「净变差不写盘」那道闸形同虚设——实测 rekkas2023Standardized
        # 带 tag 从 34 掉到 30，却因为总句数 50 > 34 而被判成增长照常写盘。
        new_n = (sum(1 for s in cr.sections for st in s.sentences if st.tag in _TAG_MARK)
                 if (cr and cr.sections) else 0)
        all_n = sum(len(s.sentences) for s in cr.sections) if (cr and cr.sections) else 0
        old_n = len(entry.get("highlights") or [])
        if not done or not cr or not cr.sections or new_n == 0:
            print("   ❌ 重读未产出，跳过（不写盘）", flush=True)
            reason, llm_dead = classify_failure(cr_diag, err)
            led["failed"][ck] = {"at": stamp, "reason": reason,
                                 "had_fulltext": bool(cr_diag.get("from_full_text"))}
            if llm_dead:
                print("   ⛔ 模型侧不可用（额度/限流/鉴权），**不是抓不到全文**：{}"
                      .format((cr_diag.get("llm_error") or str(err))[:120]), flush=True)
            fail += 1
            # expand 批里「干净的 no_output」= 全文压根抓不到（无 DOI/闭源），是结构性
            # 缺口而非通路故障，实测头 29 篇就这么挂了 24 篇（13 篇有 DOI 但闭源、
            # 11 篇无任何标识）——把它计进连败会让熔断在正常情况下不停误跳。抛异常的
            # 那种才计：限流/欠费/服务不可用走的是异常路径。
            if counts_toward_streak(reason, expand, err):
                streak += 1
            # 熔断：单篇失败是常事（抓不到全文/解析不出），但**连着**失败几乎只有一种
            # 成因——通路级故障（订阅限流、欠费、Ollama 挂）。这批要跑十来个小时且每篇
            # 都真花额度，不熔断就会在故障期间把剩下几十篇全烧成 failed，还得人工挑出来
            # 重跑。账本已落盘，修好后原样重跑即可，会自动跳过已完成的。
            # --only-failed 跑的本来就是「上一轮抓不到全文」的篇目，连续失败是预期常态
            # 而非通路故障信号，此时熔断纯属误伤（实测一进去就连挂 3 篇直接中止，
            # 后面能捞回来的根本没轮到）。只在正常批跑时熔断。
            # expand 批（索引层升格）里「本来就没 OA 全文」占相当比例，连挂 3 篇是常态
            # 而非通路故障；但**完全不熔断**又会在真限流/欠费时把整批烧成 failed，所以
            # 只放宽阈值不取消（172 篇 INCLUDE+high 里 41 篇 DOI/arXiv 皆无，实测基线）。
            stop_at = _EXPAND_FAIL_STREAK_STOP if expand else _FAIL_STREAK_STOP
            if streak >= stop_at and not getattr(args, "only_failed", False):
                save_ledger(notes_dir, led, expand)
                print("\n⛔ 连续 {} 篇失败，判定通路级故障（限流/欠费/服务不可用），中止。\n"
                      "   已完成的都在账本里，修好后重跑本命令会自动续上。".format(streak),
                      file=sys.stderr)
                return 1
            continue
        # expand 批的目标就是「升格成全文精读」：拿不到全文而退化成摘要级时，写进去会把
        # 篇目钉成 done（下次不再重试），却仍是索引层（has_full_text_reading 恒假），
        # 等于用一份摘要脑补的精读堵死了将来补 PDF 的机会：done 会让它下次被跳过，而
        # has_full_text_reading 仍是假，两头不着。宁可判失败，进待下载清单等 PDF。
        # 摘要级产出**永远不许覆盖一份已有的全文精读**：写进去会把 sidecar/索引的
        # has_full_text_reading 从真翻成假（_apply_to_sidecar 按 cr.from_full_text 写），
        # 而回执打 ✅、退出码 0——一份真全文精读就这样被一份摘要脑补的替掉，事后只能靠人翻库发现。
        # 默认两批都不收摘要级：补深度批的目标本就都是全文精读篇目（覆盖=降级）；expand 批的目标
        # 是「升格成全文精读」，收了会把篇目钉成 done 却仍是索引层，两头不着。
        # `--accept-abstract` 是给「闭源、全文确实拿不到，退而求其次留一份摘要级」那批的逃生门
        # （见 docs/bugs/2026-09-04-abstract-fallback-dead.md）：它只放开「本来就没有全文精读」的
        # 篇目，**永远不放开覆盖既有全文精读**。
        if cr and not cr.from_full_text and (entry.get("has_full_text_reading") or not accept_abstract):
            why = ("既有的是**全文精读**，覆盖会把 has_full_text_reading 翻成假"
                   if entry.get("has_full_text_reading")
                   else "本批不收摘要级（要收请加 --accept-abstract）")
            print("   ❌ 只拿到摘要级（非全文），{}".format(why), flush=True)
            led["failed"][ck] = {"at": stamp, "reason": "abstract_only",
                                 "had_fulltext": bool(cr_diag.get("from_full_text"))}
            fail += 1
            # 这条**也要过熔断**：拒收发生在 LLM 已经读完之后，每篇都真花了额度。
            # 补深度批的目标集本就都是全文精读篇目，连着退化成摘要级 = 全文通路整体坏了，
            # 该停批而不是把 200 篇的额度烧光（第 2 轮压测 CONFIRMED：此前这条 continue
            # 完全绕过 streak）。expand 批沿用既有豁免——那批抓不到全文是结构性常态。
            if counts_toward_streak("abstract_only", expand, None):
                streak += 1
                if streak >= (_EXPAND_FAIL_STREAK_STOP if expand else _FAIL_STREAK_STOP) \
                        and not getattr(args, "only_failed", False):
                    save_ledger(notes_dir, led, expand)
                    print("\n⛔ 连续 {} 篇只拿到摘要级，判定全文通路整体故障，中止。\n"
                          "   已完成的都在账本里，修好后重跑本命令会自动续上。".format(streak),
                          file=sys.stderr)
                    return 1
            continue
        if proc.closeread_deep and not expand and (
            cr_diag.get("deep_fallback_reason")
            or getattr(cr, "reading_depth", None) == "single-call"
        ):
            fb_reason = cr_diag.get("deep_fallback_reason") or "single-call"
            print("   ❌ 分块深读失败回退单跳（{}），拒绝覆盖写盘".format(fb_reason), flush=True)
            led["failed"][ck] = {
                "at": stamp,
                "reason": "{}:{}".format(DEEP_FALLBACK_REASON, str(fb_reason)[:120]),
                "had_fulltext": bool(cr_diag.get("from_full_text", True)),
            }
            fail += 1
            streak += 1
            if streak >= _FAIL_STREAK_STOP and not getattr(args, "only_failed", False):
                save_ledger(notes_dir, led, expand)
                print("\n⛔ 连续 {} 篇失败，判定通路级故障（限流/欠费/服务不可用），中止。\n"
                      "   已完成的都在账本里，修好后重跑本命令会自动续上。".format(streak),
                      file=sys.stderr)
                return 1
            continue
        # 净变差就不写：深读产出反而少于既有，多半是这次抓全文失败退化成摘要级，
        # 写进去等于用坏数据覆盖好数据。宁可留旧的，让它下次再来。
        if new_n < old_n:
            print("   ❌ 新产出 {} 条 < 既有 {} 条，判定退化，不写盘".format(new_n, old_n), flush=True)
            led["failed"][ck] = {"at": stamp, "reason": "fewer:{}<{}".format(new_n, old_n)}
            fail += 1
            streak += 1     # 退化多半也是抓全文失败退化成摘要级，同样按通路故障计
            continue

        fb_note = (" | 回退单跳({})".format(cr_diag["deep_fallback_reason"])
                   if expand and cr_diag.get("deep_fallback_reason") else "")
        print("   ✅ 带tag {} → {} 条（总句 {}）| 全文={} 源={} 块={} {}{}".format(
            old_n, new_n, all_n, cr.from_full_text, cr.source,
            getattr(cr, "n_chunks", "?"),
            "截断" if getattr(cr, "truncated", False) else "",
            fb_note))
        print("      sections: {}".format(
            ", ".join("{}({})".format(s.heading, len(s.sentences)) for s in cr.sections)))

        if not args.apply:
            continue

        md_path = notes_dir / (entry.get("note_file") or "")
        if not md_path.exists():
            print("   ❌ 札记文件不存在：{}".format(md_path), flush=True)
            led["failed"][ck] = {"at": stamp, "reason": "no_md"}
            fail += 1
            continue
        sc_path = sidecar_path(notes_dir, entry["note_file"])
        bdir = backup_files(notes_dir, stamp, [md_path, sc_path])
        try:
            text = md_path.read_text(encoding="utf-8")
            new_text, o_lines, n_lines = replace_closeread(
                text, ck, entry.get("note_line"), _render_closeread(cr))
            # tmp 带 pid：固定名时两个进程会共用同一路径、互相截断（同 save_ledger 那条）
            tmp = md_path.with_name("{}.tmp-{}".format(md_path.name, os.getpid()))
            with open(tmp, "w", encoding="utf-8") as _f:
                _f.write(new_text)
                _f.flush()
                os.fsync(_f.fileno())
            tmp.replace(md_path)
            note = update_sidecar(sc_path, ck, cr)
        except Exception as e:                        # noqa: BLE001
            print("   ❌ 写盘失败：{}\n      备份在 {}，可用 restore 还原".format(e, bdir), flush=True)
            led["failed"][ck] = {"at": stamp, "reason": "write:{}".format(e)}
            fail += 1
            save_ledger(notes_dir, led, expand)
            continue
        print("   💾 md 精读节 {} 行 → {} 行 | {} | 备份 {}".format(
            o_lines, n_lines, note, bdir.name))
        led["failed"].pop(ck, None)   # 重试成功就不再挂在失败清单上
        used_pdf = local if local is not None else repo_path("output/scholar_pdfs") / "{}.pdf".format(seg.paper_id[:16])
        led["done"][ck] = {"at": stamp, "old": old_n, "new": new_n, "all": all_n,
                           "note_file": entry.get("note_file"), "backup": bdir.name,
                           # 这篇深读用的 PDF：原文截图靠它（attach_shots 优先读这一项）
                           "pdf": str(Path(used_pdf).resolve()) if Path(used_pdf).is_file() else None}
        ok += 1
        streak = 0
        _save_ledger_or_shout(notes_dir, led, expand, ck, bdir)
        _attach_shots_best_effort(notes_dir, settings, led, {entry.get("note_file"): {ck}}, shot_cache)

    try:
        save_ledger(notes_dir, led, expand)
    except Exception as e:                                # noqa: BLE001
        logger.error("⛔ 收尾写账本失败（{}）：本轮成功 {} 篇的进度可能没落盘，"
                     "下一轮会重跑它们。请修好磁盘/权限后重跑。", e, ok)
        return 1
    print("\n完成：成功 {} / 失败 {}{}".format(
        ok, fail, "" if args.apply else "（干跑，未写盘）"))
    if ok and args.apply:
        print("下一步（本脚本不自动做）：刷新 literature_index → 跑 notes_embed.py 同步向量库", flush=True)
    return 0 if fail == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="给 auto 存量单跳精读补深度重读")
    ap.add_argument("--config", default="")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("scan", help="看盘子")
    sc.add_argument("--expand", action="store_true",
                    help="看**索引层**（没做过全文精读）那批的盘子，而非补深度那批")
    r = sub.add_parser("run", help="重读（默认干跑，--apply 才写盘）")
    r.add_argument("--citekey", action="append", help="指定 citekey（可重复）")
    r.add_argument("--decision", default="", help="按裁决过滤，如 INCLUDE")
    r.add_argument("--tier", default="", help="按优先级过滤，如 high")
    r.add_argument("--limit", type=int, default=0)
    r.add_argument("--apply", action="store_true", help="真写盘（默认只干跑）")
    r.add_argument("--redo", action="store_true", help="连账本里已完成的也重跑")
    r.add_argument("--pdf-dir", default="",
                   help="手工下载的 PDF 目录（文件名用 citekey/doi/arxiv 均可）；命中即用本地 "
                        "PDF 深读，绕开被反爬挡死的出版商站点")
    r.add_argument("--only-failed", action="store_true",
                   help="只跑账本里失败过的（配 --pdf-dir 补全文后重试）")
    r.add_argument("--expand", action="store_true",
                   help="扩大精读面：跑**没做过全文精读**的索引层篇目（独立账本）")
    r.add_argument("--accept-abstract", action="store_true",
                   help="全文抓不到时**接受摘要级产出**（只对本来就没有全文精读的篇目放开；"
                        "绝不覆盖既有全文精读）。默认关：关着时连摘要都不供给，close_read 立刻返回、"
                        "不花 LLM——否则读完再丢弃，比不读还贵")
    s = sub.add_parser("restore", help="从备份还原")
    s.add_argument("backup", help="备份目录名或绝对路径")
    args = ap.parse_args()

    # load_scholar_settings 的 config 走 repo_path()，不吃 None——没传就别传。
    settings = (load_scholar_settings(args.config, patch_gemini=False)
                if args.config else load_scholar_settings(patch_gemini=False))
    notes_dir = Path(settings.processing.notes_dir)
    if args.cmd == "restore":
        return cmd_restore(notes_dir, args.backup)
    index = json.loads((notes_dir / INDEX_NAME).read_text(encoding="utf-8"))
    if args.cmd == "scan":
        return cmd_scan(notes_dir, index, getattr(args, "expand", False))
    return cmd_run(args, settings, notes_dir, index)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断（已完成的篇目已记进账本，重跑会自动跳过）", file=sys.stderr)
        sys.exit(130)
