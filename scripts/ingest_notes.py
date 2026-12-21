# -*- coding: utf-8 -*-
"""按周/按需入库：把 digest 判过的论文接上「精读 → 周札记」。

周报（digest）每周一 09:00 判完就把结果丢在 output/scholar_digest/，从不写札记。
本 CLI 复用那批**已有的 filter-v3 裁决**（不重跑 LLM 筛选），补上精读与落盘，
产出 `科研札记_YYYY-MM-DD_全文精读.md`（周一日期）。

三条入口：
  # 看本周 digest 判出了什么（不写盘）
  PYTHONPATH=. python scripts/ingest_notes.py --list

  # 只入其中几篇（序号同 --list）
  PYTHONPATH=. python scripts/ingest_notes.py --pick 2,3,5

  # 本周全部入库（无人值守，launchd 周一 09:30 用这条）
  PYTHONPATH=. python scripts/ingest_notes.py --auto

  # 任意 DOI / arXiv id / 标题，一行一个（可能压根没在 Scholar 告警里出现过）
  PYTHONPATH=. python scripts/ingest_notes.py --papers papers.txt

本地 PDF 走另一条链路（三段式 agent 交叉核验）：
  PYTHONPATH=. python scripts/read_pdf.py ingest <目录或 PDF 路径>

入库确认（WO-8a，可信度加固）：digest 窗口的入口（默认 / --week / --since）**只放行用户已在
弹窗里确认保留的论文**——确认由 scripts/confirm_ingest.py 完成（launchd 每日 10:00 提醒），
未确认的挂起，不入库、不精读。旧行为（digest 入选的全部入库）用 --no-confirm 或环境变量
SCHOLAR_NO_CONFIRM=1。--papers（手动给标识符）不经确认；回填 / manual 系列本来就不走这里。

退出码：0 成功 / 1 无论文可入或入库出错（含补勾论文无法重建、另一个入库进程正在运行）/
2 配置或输入错误 / 3 札记已正常入库但概念页未全部更新成功（不是入库失败，是它的派生产物
这一轮没跟上，见 topics.trigger_topic_refresh）/ 4 经确认闸门放行的论文全部已在库、无新论文
可入（confirm_ingest 据此标记已入库，不计失败）。
"""
import argparse
import json
import os
import sys
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.scholar import confirm as C                         # noqa: E402
from src.scholar.confirm import INGEST_LOCK_FILE, acquire_ingest_lock as _acquire_ingest_lock  # noqa: E402
from src.scholar import ingest as ing                        # noqa: E402
from src.scholar.paths import repo_path                         # noqa: E402
from src.scholar.settings import load_scholar_settings       # noqa: E402
from src.utils.logger import get_logger                      # noqa: E402
from src.utils.notify import notify                          # noqa: E402

logger = get_logger("ingest_cli")

EXIT_ALL_IN_LIBRARY = 4


def _label_arg(v):
    """--label 的 argparse type：入口拦下 NOTE_MD_RE 认不出的畸形标签。

    不拦的话札记照常落盘、退出 0，但文件名进不了 literature_index——对 seen/
    向量库/vault 全部不可见，下月 digest 把同批论文当新论文重复精读（详见
    notes_index.validate_note_label 的注释）。空串放行 = 用默认（所属周的周一）。
    """
    if not v:
        return v
    from src.scholar.notes_index import validate_note_label
    try:
        return validate_note_label(v)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))


def _refresh_index_and_vectors(settings) -> None:
    """刷文献索引 + best-effort 同步向量库。**空窗周也必须走一遍**。

    为什么不能挂在「有新论文」分支里：本脚本（周一 09:30 launchd）是向量库唯一的
    自动同步入口，而向量库会因为**入库之外的原因**变旧——改键（audit_citekeys_vs_pmlr
    --apply / notes_index --fix-collisions）、改元数据、手工重建索引，都会让 chunk 上的
    citekey/year 与磁盘对不上。「本批没有新内容要嵌」不蕴含「向量库不需要动」：
    索引可能因为改键而变了，而入库批次是空的。原先两条「无新论文」早退直接 return 1，
    跳过这一整段，于是只要连着几周没有新论文，陈旧状态就无限期存续，且日志上只写着
    「无新论文」——读起来像一切正常。

    向量同步走 best-effort（收敛在 embed_store.sync_store_best_effort，契约见其
    docstring）：周一无人值守绝不能因 Ollama 没起而失败，缺一次同步不影响入库结果。
    """
    from src.scholar.notes_index import update_index, write_outputs
    from src.scholar.embed_store import sync_store_best_effort
    nd = Path(settings.processing.notes_dir)
    index_data = update_index(nd)
    write_outputs(index_data, nd)      # 增量：只重解析新增的周文件
    logger.info("文献索引已刷新")
    sync_store_best_effort(nd, index_data, settings,
                           notify_title="Scholar 周入库", context="入库")


def _apply_confirm_gate(segs, settings, args, since, until, status_out=None):
    """入库确认闸门（WO-8a）：只留用户已确认保留的；原判 EXCLUDE 被勾上的由 sidecar 重建补入。

    status_out（可选 dict）回写 rebuild_failed：补勾论文无法重建的篇数。

    未确认的是**挂起**不是丢弃：这里只统计、告警，队列状态不动。全部挂起时无人值守的 job
    不能静默——通知里写明怎么确认，否则漏装确认 job 的人会看到「每周都没入库」却没有任何信号。
    """
    from src.scholar.notes_index import INDEX_JSON, load_seen_keys
    nd = Path(settings.processing.notes_dir)
    gate = C.gate_segments(segs, nd, repo_path(args.digest_dir), since, until,
                           seen=load_seen_keys(nd / INDEX_JSON),
                           sync=not (args.list_only or args.dry_run))
    logger.info("入库确认闸门：放行 {} 篇（其中 {} 篇为推翻筛选器原判 EXCLUDE 的补勾）｜"
                "待确认 {}｜已丢弃 {}".format(len(gate.segs), gate.n_override, gate.n_pending, gate.n_dropped))
    if status_out is not None:
        status_out["rebuild_failed"] = gate.n_rebuild_failed
    if gate.n_rebuild_failed:
        logger.warning("  ⚠️ {} 篇论文无法从原批次重建，本轮未入库".format(gate.n_rebuild_failed))
        if not (args.list_only or args.dry_run):
            notify("Scholar 周入库", "{} 篇已确认保留的论文无法从原批次重建，"
                                    "本轮未入库，请查日志".format(gate.n_rebuild_failed))
    if gate.n_pending:
        msg = "{} 篇论文待确认入库（未确认的不会入库/精读）：python scripts/confirm_ingest.py".format(gate.n_pending)
        print(msg, file=sys.stderr)
        if not gate.segs and not (args.list_only or args.dry_run or getattr(args, "quiet_pending", False)):
            notify("Scholar 周入库", msg)
    return gate.segs


def parse_pick(spec: str, n: int) -> list:
    """`2,3,5` 或 `1-4,7` → 0-based 下标；越界即报错，不静默忽略（少入库比乱入库更难发现）。"""
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part.lstrip("-"):
            a, _, b = part.partition("-")
            lo, hi = int(a), int(b)
        else:
            lo = hi = int(part)
        if lo < 1 or hi > n or lo > hi:
            raise ValueError("序号 {} 超出 1..{}".format(part, n))
        out.extend(range(lo - 1, hi))
    seen, uniq = set(), []
    for i in out:
        if i not in seen:
            seen.add(i)
            uniq.append(i)
    return uniq


def finish_report(rep: dict, topics_ok: bool) -> int:
    """打印收尾回执并给出退出码。抽成函数是为了能被测试盯住——这里是**唯一全自动写库**的
    launchd job（周一 09:30 com.xlbd.scholar-weekly-ingest），没有人看终端，接线断掉时
    没有别的信号会响（2026-09-04 第 3 轮审计 CONFIRMED：sidecar 写失败此前既不 notify
    也不改退出码，而量尺永久不可恢复——md 不存那三个字段）。

    退出码语义：
      1 = 本次入库本身出了问题（sidecar 写失败、量尺永久丢失属此类）；
      3 = 入库成功但**派生产物**没跟上（概念页未全部更新），与 backfill_notes 同义；
      0 = 都好。两者并存时报更严重的那个。
    """
    print("\n{}".format("=" * 66))
    print("✅ {} 篇 → {}".format(rep["count"], rep["md"]))
    print("   全文精读 {} 篇 · citekey 命中 {}/{}".format(
        rep["full_text"], rep["citekey"], rep["count"]))
    sidecar_lost = rep.get("sidecar_ok") is False
    if sidecar_lost:
        print("   ⛔ 本周札记的索引 sidecar 写失败：阅读深度量尺无法从 md 回读、**永久丢失**（见上方错误）")
        notify("Scholar 周入库", "本周札记 sidecar 写失败，阅读深度量尺永久丢失，请查日志并重跑")
    if not topics_ok:
        print("   ⚠️ 概念页未全部更新成功，详见上方日志（不影响本次入库结果）")
    print("=" * 66)
    if sidecar_lost:
        return 1
    return 0 if topics_ok else 3


def main() -> int:
    ap = argparse.ArgumentParser(description="把 digest 判过的论文入库成周札记")
    src = ap.add_argument_group("来源（三选一，默认读本周 digest）")
    src.add_argument("--papers", default="", metavar="FILE",
                     help="任意 DOI/arXiv id/标题列表，一行一个（# 起头为注释）")
    src.add_argument("--week", default="", metavar="YYYY-MM-DD",
                     help="指定某周（该日期所在自然周，默认本周）")
    src.add_argument("--since", default="", metavar="YYYY-MM-DD", help="自定义起始日（覆盖 --week）")
    src.add_argument("--until", default="", metavar="YYYY-MM-DD", help="自定义结束日")

    act = ap.add_argument_group("动作")
    act.add_argument("--list", action="store_true", dest="list_only", help="只列出候选，不写盘")
    act.add_argument("--pick", default="", metavar="2,3,5", help="只入指定序号（同 --list 的编号）")
    act.add_argument("--auto", action="store_true", help="全部入库（无人值守；等价于不给 --pick）")

    ap.add_argument("--config", default="config/scholar.env")
    ap.add_argument("--profile", default="", help="激活研究方向 profile 名（覆盖 active_profile）")
    ap.add_argument("--notes-dir", default="", help="覆盖配置中的札记库输出目录")
    ap.add_argument("--digest-dir", default="output/scholar_digest")
    ap.add_argument("--top-n", type=int, default=5, help="全文精读篇数（默认 5）")
    ap.add_argument("--no-close-read", action="store_true", help="跳过全文精读（快，只出摘要级）")
    ap.add_argument("--no-index", action="store_true",
                    help="收尾不刷新文献索引（B3：会隐式一并跳过概念页更新——概念页路由依赖"
                         "刚刷新的索引/向量库，即使不加 --no-topics 也不会更新）")
    ap.add_argument("--no-topics", action="store_true",
                    help="收尾不更新概念页（只入库不重合成；概念页可事后单独跑 build_topics.py。"
                         "注意 --no-index 会隐式吞掉这个开关的独立语义，见其帮助文本）")
    ap.add_argument("--no-dedup", action="store_true", help="不跨库去重（调试用；会产生重复条目）")
    ap.add_argument("--label", default="", type=_label_arg,
                    help="覆盖札记标签 YYYY-MM[-DD][-批次名]（默认所属周的周一日期）")
    ap.add_argument("--no-confirm", action="store_true",
                    help="跳过入库确认，digest 入选的全部直接入库（旧行为；补跑/测试用。"
                         "环境变量 SCHOLAR_NO_CONFIRM=1 等价）")
    ap.add_argument("--quiet-pending", action="store_true",
                    help="有待确认论文挂起时仅落日志/stderr，不弹系统通知（供 09:30 兜底 launchd 任务使用，避免早于 10:00 auto_triage 误报）")
    ap.add_argument("--dry-run", action="store_true", help="走到写盘前停下")
    args = ap.parse_args()

    if args.top_n < 0:
        ap.error("--top-n 不能为负")
    if args.pick and args.auto:
        ap.error("--pick 与 --auto 互斥")
    if args.profile:
        from src.scholar.research_profile import apply_profile_arg
        try:
            apply_profile_arg(args.profile)
        except (ValueError, FileNotFoundError) as e:
            print("❌ {}".format(e), file=sys.stderr)
            return 2

    # 加载/锚定/gemini 补丁统一走 load_scholar_settings（F1 收敛，契约见其 docstring）
    try:
        settings = load_scholar_settings(args.config, require=True)
    except FileNotFoundError as e:
        print("找不到配置：{}".format(e), file=sys.stderr)
        return 2
    if args.notes_dir:
        settings.processing.notes_dir = repo_path(args.notes_dir)

    ingest_lock = None
    if not (args.list_only or args.dry_run):
        ingest_lock = _acquire_ingest_lock(Path(settings.processing.notes_dir))
        if ingest_lock is None:
            logger.error("⛔ 另一个入库进程正在运行（{}/_pending/{} 被占用），本次不执行".format(
                settings.processing.notes_dir, INGEST_LOCK_FILE))
            return 1

    # ---- 收集候选 ----
    gated_empty = False       # 闸门把 digest 入选的全部挂起/丢弃了（≠ digest 本来就没有入选）
    gated = False             # 候选来自确认闸门（confirm_ingest 依退出码 4 识别「都已在库」）
    rebuild_failed = False    # 有已确认的补勾论文没能重建（不能让调用方当成全部入库）
    ingested_keys = set()

    def mark_confirmed():
        if args.dry_run or args.list_only:
            return
        nd = settings.processing.notes_dir
        for _, q in C.list_queues(nd):
            if any(it.get("state") == "keep" and not it.get("ingested_at")
                   and it["dedup_key"] in ingested_keys for it in q["items"]):
                C.mark_ingested(nd, q["run_date"], include_keys=ingested_keys)

    if args.papers:
        pf = Path(args.papers)
        if not pf.exists():
            print("找不到列表文件：{}".format(pf), file=sys.stderr)
            return 2
        ids = ing.parse_identifiers(pf.read_text(encoding="utf-8"))
        if not ids:
            print("列表为空：{}".format(pf), file=sys.stderr)
            return 2
        logger.info("手动列表 {} 条，正在抓元数据…".format(len(ids)))
        email = settings.processing.zotero_email or settings.processing.external_email or ""
        segs = ing.segments_from_identifiers(ids, email=email)
        if not segs:
            logger.warning("一条都没解析出来")
            return 1
        logger.info("解析到 {}/{} 篇，正在打维度标签…".format(len(segs), len(ids)))
        ing.classify_segments(segs, settings, force_include=True)
        label = args.label or ing.week_label()
    else:
        try:
            if args.since:
                since = datetime.strptime(args.since, "%Y-%m-%d").date()
                until = (datetime.strptime(args.until, "%Y-%m-%d").date()
                         if args.until else date.today())
            else:
                anchor = (datetime.strptime(args.week, "%Y-%m-%d").date()
                          if args.week else date.today())
                since = ing.week_monday(anchor)
                until = since + timedelta(days=6)
        except ValueError as e:
            print("日期格式应为 YYYY-MM-DD：{}".format(e), file=sys.stderr)
            return 2
        segs = ing.load_digest_segments(repo_path(args.digest_dir), since=since, until=until)
        label = args.label or since.strftime("%Y-%m-%d")
        logger.info("digest 窗口 {} → {}：入选 {} 篇（复用已有裁决，未重跑筛选）".format(
            since, until, len(segs)))
        if not (args.no_confirm or os.environ.get("SCHOLAR_NO_CONFIRM")):
            had_candidates = bool(segs)
            gate_status = {}
            segs = _apply_confirm_gate(segs, settings, args, since, until, status_out=gate_status)
            gated, rebuild_failed = True, gate_status.get("rebuild_failed", 0) > 0
            gated_empty = had_candidates and not segs

    if not segs:
        print("该窗口没有入选论文。" if not gated_empty
              else "该窗口的入选论文都还没有确认保留（待确认 / 已丢弃），本轮不入库。", file=sys.stderr)
        # 与「无新论文」同理（_refresh_index_and_vectors 文档）：本批为空 ≠ 向量库不用动。
        # 两种空批都刷：digest 窗口零入选、入选都还没确认——索引/向量库可能因改键等
        # 入库之外的原因变旧。曾有一版只刷 gated_empty（挡掉了零入选的空周）。
        if not (args.no_index or args.list_only or args.dry_run):
            _refresh_index_and_vectors(settings)
        return 1

    # ---- 跨库去重（**在列清单之前**）----
    # digest 目录里混着历史 backfill 跑出来的产物（date_range 被外部检索撑到 2008 年，
    # 无法靠跨度区分），指定历史周会捞出几千篇早已入库的。先去重再展示，
    # 让 --list 显示的就是真正会入库的，--pick 的序号也才有意义。
    seen = None
    if not args.no_dedup:
        from src.scholar.notes_index import INDEX_JSON, load_seen_keys
        # 剔除本 label 自己文件的键：同一周第二次入库时，上一批论文不被 seen 判成
        # 「库里已有」——否则 run_ingest 的覆盖守卫必然拒绝（新批永远缺上一批的键），
        # 且守卫报错建议的「把上一批一起传入」会在这里被剥掉、根本传不进去。
        # 剔掉后：--auto/--pick 把上一批与新批一起选上 → 覆盖守卫的 missing_dk 为空
        # → 同一周多次跑真正落在同一个文件上（week_label 的既定语义）。
        seen = load_seen_keys(Path(settings.processing.notes_dir) / INDEX_JSON,
                              exclude_months={label})
        before = len(segs)
        # 只筛不改 seen——真正的去重（含元数据增强后的第二轮）在 run_ingest 里做
        fresh = []
        for seg in segs:
            key = ing.dedup_key(seg.metadata)
            if key in seen:
                ingested_keys.add(key)
            else:
                fresh.append(seg)
        segs = fresh
        if before != len(segs):
            logger.info("跨库去重：{} 篇已在札记库中（索引 {} 键），剩 {} 篇".format(
                before - len(segs), len(seen), len(segs)))
        if not segs:
            print("该窗口的论文都已入库，无新论文。", file=sys.stderr)
            # 空窗周也要过一遍索引+向量同步（见 _refresh_index_and_vectors 的文档）。
            # --list / --dry-run 是只看不写的入口，保持零写盘。
            if not (args.no_index or args.list_only or args.dry_run):
                _refresh_index_and_vectors(settings)
            mark_confirmed()
            return EXIT_ALL_IN_LIBRARY if gated and not rebuild_failed else 1

    # ---- 挑选 ----
    if args.pick:
        try:
            idx = parse_pick(args.pick, len(segs))
        except ValueError as e:
            print("--pick 解析失败：{}".format(e), file=sys.stderr)
            return 2
        segs = [segs[i] for i in idx]

    print("\n候选 {} 篇（label={}）：".format(len(segs), label))
    print("\n".join(ing.describe(segs)))
    if args.list_only:
        print("\n（--list 只看不写。用 --pick 2,3,5 入其中几篇，或 --auto 全入。）")
        return 0

    if args.dry_run:
        print("\n【dry-run】待入 {} 篇 → 科研札记_{}_全文精读.md（全文精读 top-{}）".format(
            len(segs), label, 0 if args.no_close_read else args.top_n))
        return 0

    # 元数据增强可能补出 DOI，回写确认状态需保留入库前的队列键。
    ingested_keys.update(ing.dedup_key(s.metadata) for s in segs)
    rep = ing.run_ingest(segs, settings, label, top_n=args.top_n,
                         close_read=not args.no_close_read, seen=seen)
    if rep["status"] == "empty":
        print("\n去重后无新论文，未写盘。", file=sys.stderr)
        # 同上：本批为空 ≠ 向量库不用动（改键/改元数据同样会让它变旧）
        if not args.no_index:
            _refresh_index_and_vectors(settings)
        mark_confirmed()
        return EXIT_ALL_IN_LIBRARY if gated and not rebuild_failed else 1

    if rep.get("sidecar_ok") is not False:
        mark_confirmed()
    topics_ok = True    # W3：默认"没什么好担心的"——no_index/no_topics 都是主动跳过，不是失败
    if not args.no_index:
        _refresh_index_and_vectors(settings)
        # 概念页跟着新论文长（P2）。放在索引+向量库之后：路由要靠向量库跑召回，
        # 而向量库刚在上一步同步过，这时才看得见本批新入库的句子。
        # 触发器收敛在 topics.trigger_topic_refresh（W3/W6/W7/Y3 战史见其 docstring）。
        if not args.no_topics:
            from src.scholar.topics import trigger_topic_refresh
            topics_ok = trigger_topic_refresh(
                settings.processing.notes_dir, note_md=rep["md"],
                notify_title="Scholar 周入库", subject="札记已正常入库",
                weekly_digest=True).ok

    rc = finish_report(rep, topics_ok)
    if rebuild_failed:
        print("   ⛔ 部分已确认的论文未能重建、本轮未入库（见上方告警）")
        return 1
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        # --auto 的窗口是本自然周，下周一的运行不会回捞上周：失败那周若无人知晓，
        # 该周 digest 判过的论文就永远不进札记库。fail-fast（run_ingest 的 0/N
        # RuntimeError、load_seen_keys 的索引损坏 RuntimeError）必须配套当场告警，
        # 「重跑即恢复」的前提——有人知道要重跑——才成立。
        traceback.print_exc()
        notify("周度札记入库失败", "{}: {}".format(type(e).__name__, str(e)[:200]))
        sys.exit(1)
