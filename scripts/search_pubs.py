# -*- coding: utf-8 -*-
"""临时检索 arXiv / PubMed 的对话式 CLI（不入库，只报结果）。

复用流水线的 AcademicSearchClient，与月度 digest 完全解耦：
不写 seen、不进索引、不触发筛选/翻译。命中会对照本地
literature_index.json 标注「已在札记库」（按 DOI / arXiv id / 规范化标题）。

用法示例：
  PYTHONPATH=. python scripts/search_pubs.py "missing not at random EHR"
  PYTHONPATH=. python scripts/search_pubs.py "MNAR imputation" --source pubmed --days 90
  PYTHONPATH=. python scripts/search_pubs.py "graph transformer" --source arxiv \
      --from 2025-01-01 --to 2025-06-30 --max 10 --json
"""
import argparse
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.scholar.academic_search import AcademicSearchClient, deduplicate_items  # noqa: E402
from src.scholar.notes_index import INDEX_JSON                                 # noqa: E402
from src.scholar.research_profile import apply_profile_arg, get_search_queries  # noqa: E402

INDEX_PATH = PROJECT_ROOT / "output" / "scholar_notes" / INDEX_JSON
MAX_CAP = 100  # PubMed efetch 走 GET，PMID 拼进 URL；上限护栏防 URL 过长/被拒

_SOURCE_LABELS = {
    "arxiv": "arXiv",
    "pubmed": "PubMed",
    "europepmc": "EuropePMC",
    "preprints": "Preprints",
    "openalex": "OpenAlex",
    "s2": "S2",
}


def _load_retracted_keys() -> set:
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        papers = (data.get("papers") if isinstance(data, dict) else None) or []
        entries = papers.values() if isinstance(papers, dict) else papers
        return {
            e.get("citekey")
            for e in entries
            if isinstance(e, dict)
            and (e.get("retracted") or str(e.get("status") or "").upper() == "RETRACTED")
            and e.get("citekey")
        }
    except Exception:
        return set()


def _best_effort_email_and_key():
    try:
        from src.scholar.settings import load_scholar_settings
        st = load_scholar_settings(require=False)
        email = getattr(st.processing, "external_email", "") or ""
        api_key = getattr(st.processing, "pubmed_api_key", "") or ""
        return email, api_key
    except Exception:
        return "", ""


def _open_search_client(email: str = ""):
    if email:
        try:
            return AcademicSearchClient(email=email)
        except TypeError:
            pass
    return AcademicSearchClient()


def _norm_title(t: str) -> str:
    # 非字母数字（含所有 CJK）折成空格；CJK 标题会归一化为空串，故只能靠 DOI/arXiv id 命中
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def _norm_doi(d: str) -> str:
    """DOI 归一化：与仓库其它模块一致——去 http(s)://doi.org/ 与 doi: 前缀、小写、去尾标点。"""
    d = (d or "").strip().lower()
    d = d.replace("https://doi.org/", "").replace("http://doi.org/", "")
    if d.startswith("doi:"):
        d = d[4:]
    return d.strip().rstrip(".,;)")


def _norm_arxiv(a: str) -> str:
    return re.sub(r"v\d+$", "", (a or "").strip().lower())


def _load_index_keys():
    """从文献索引取 DOI / arXiv id / 规范化标题 → citekey 的映射，索引缺失/损坏时静默返回空。

    三类键混在一个 dict：DOI/arXiv id 保留 '.'/'/' 等分隔符，规范化标题只剩空格分隔的
    字母数字——键空间不重叠，跨类碰撞不会发生。空串键（如纯 CJK 标题）跳过，避免 keys[""]。

    同一篇论文常有两条索引项：keeper（duplicate_of 为空，指向主/高优先札记）与跨月/同月
    低优 duplicate（duplicate_of 非空）。二者共享 DOI/标题，同键相撞。按 duplicate 先、
    keeper 后排序写入，让 keeper 覆盖 duplicate——命中时优先报主札记的 citekey。
    仍保留 duplicate（不跳过）：有 8 篇论文的唯一索引项就是 duplicate 条目，跳过会漏标已收录。
    """
    keys = {}
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        # 整块包进 try：不止 JSON 解析失败要降级，"合法 JSON 但结构诡异"（顶层是 list、
        # papers 是字符串、entry 是 int 等）同样不能把 traceback 抛给 CLI 用户。
        papers = (data.get("papers") if isinstance(data, dict) else None) or []
        entries = papers.values() if isinstance(papers, dict) else papers
        # 只保留 dict 条目：混进非 dict（脏数据/手改坏）时跳过而非崩，且让 sorted 的 e.get 安全。
        entries = [e for e in entries if isinstance(e, dict)]
        for entry in sorted(entries, key=lambda e: not e.get("duplicate_of")):
            ck = entry.get("citekey") or "?"
            if entry.get("doi"):
                k = _norm_doi(entry["doi"])
                if k:
                    keys[k] = ck
            if entry.get("arxiv_id"):
                k = _norm_arxiv(entry["arxiv_id"])
                if k:
                    keys[k] = ck
            if entry.get("title"):
                k = _norm_title(entry["title"])
                if k:
                    keys[k] = ck
    except Exception:
        return keys
    return keys


def _in_library(item, index_keys):
    doi = _norm_doi(item.get("doi") or "")
    if doi and doi in index_keys:
        return index_keys[doi]
    aid = _norm_arxiv(item.get("arxiv_id") or "")
    if aid and aid in index_keys:
        return index_keys[aid]
    nt = _norm_title(item.get("title", ""))
    if nt and nt in index_keys:
        return index_keys[nt]
    return None


def _parse_date(s: str) -> date:
    # 抛 ArgumentTypeError（而非裸 ValueError）：argparse 直接透传本消息，
    # 否则用户看到的是 "invalid _parse_date value" 这种泄漏函数名的费解报错。
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"日期须为 YYYY-MM-DD 格式（如 2025-01-31），收到: {s!r}")


def main():
    ap = argparse.ArgumentParser(
        description="多源学术文献检索 CLI（不入库、只报结果，命中标注是否在札记库与撤稿状态）。",
        epilog=(
            "示例：\n"
            "  search_pubs.py '\"missing not at random\"[tiab]' --source pubmed --max 3\n"
            "  search_pubs.py 'ti:\"graph transformer\"' --source arxiv --max 5\n"
            "  search_pubs.py 'sepsis digital twin' --source multi --dedup --days 180\n"
            "  search_pubs.py --snowball 10.1056/NEJMoa1200303 --direction both --json\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("query", nargs="?", default="",
                    help="检索式（PubMed 支持 [tiab]，arXiv 支持 ti:/abs:/cat:；--snowball 或 --expand-profile 时可省略）")
    ap.add_argument("--source",
                    choices=["arxiv", "pubmed", "europepmc", "preprints", "openalex", "s2", "all", "multi"],
                    default="all",
                    help="检索源：all=arXiv+PubMed；multi=arXiv+PubMed+EuropePMC+OpenAlex")
    ap.add_argument("--max", type=int, default=15,
                    help=f"每个源的最大结果数（默认 15，上限 {MAX_CAP}）")
    ap.add_argument("--days", type=int, default=None,
                    help="只要最近 N 天（与 --from/--to 互斥）")
    ap.add_argument("--from", dest="date_from", type=_parse_date, default=None,
                    metavar="YYYY-MM-DD", help="起始日期（须与 --to 配对；与 --days 互斥）")
    ap.add_argument("--to", dest="date_to", type=_parse_date, default=None,
                    metavar="YYYY-MM-DD", help="结束日期（须与 --from 配对）")
    ap.add_argument("--sort", choices=["date", "relevance", "cited"], default="date",
                    help="排序方式：date / relevance / cited")
    ap.add_argument("--min-citations", type=int, default=None, help="最低被引数过滤（OpenAlex/S2）")
    ap.add_argument("--oa-only", action="store_true", help="仅开放获取文献（OpenAlex）")
    ap.add_argument("--dedup", action="store_true", help="多源结果合并去重（--source multi 默认开启）")
    ap.add_argument("--snowball", default="", metavar="ID",
                    help="按 DOI / arXiv / PMID / OpenAlex ID 做引文滚雪球检索")
    ap.add_argument("--direction", choices=["refs", "cites", "both"], default="both",
                    help="滚雪球方向：refs(参考文献) / cites(施引文献) / both")
    ap.add_argument("--profile", default="", help="指定研究方向 profile 名")
    ap.add_argument("--expand-profile", action="store_true",
                    help="按激活 profile 的 search_queries 自动展开多源检索")
    ap.add_argument("--abstract", action="store_true", help="打印完整摘要（默认截 240 字符）")
    ap.add_argument("--json", action="store_true", help="输出 JSON（date 序列化为 YYYY-MM-DD 字符串，供 agent 消费）")
    args = ap.parse_args()

    if args.profile:
        try:
            apply_profile_arg(args.profile)
        except (ValueError, FileNotFoundError) as e:
            print(f"❌ {e}", file=sys.stderr)
            sys.exit(2)

    if not args.snowball and not args.expand_profile and not (args.query or "").strip():
        ap.error("检索式为空（或传 --snowball / --expand-profile）")
    if (args.date_from is None) != (args.date_to is None):
        ap.error("--from 与 --to 必须成对出现")
    if args.days is not None and args.date_from is not None:
        ap.error("--days 与 --from/--to 互斥，二选一")
    if args.max < 1:
        ap.error("--max 至少为 1")
    if args.max > MAX_CAP:
        print(f"⚠️ --max {args.max} 超过上限，收敛到 {MAX_CAP}", file=sys.stderr)
        args.max = MAX_CAP
    date_range = (args.date_from, args.date_to) if args.date_from else None

    index_keys = _load_index_keys()
    retracted_keys = _load_retracted_keys()
    results = []
    failures = []

    if args.source == "multi":
        selected_sources = ["arxiv", "pubmed", "europepmc", "openalex"]
    elif args.source == "all":
        selected_sources = ["arxiv", "pubmed"]
    else:
        selected_sources = [args.source]

    if args.snowball:
        email, _ = _best_effort_email_and_key()
        with _open_search_client(email) as client:
            try:
                results = client.snowball_citations(
                    args.snowball, direction=args.direction, max_results=args.max,
                )
            except Exception as e:
                print(f"滚雪球检索失败: {e}", file=sys.stderr)
                sys.exit(2)
        attempted = ["Snowball({})".format(args.direction)]
    else:
        prof_queries = get_search_queries() if args.expand_profile else {}
        # 测试 monkeypatch AcademicSearchClient() 时不触发无关设置告警：单源/all 无扩展参数时保持默认空 email
        use_settings = args.source not in ("arxiv", "pubmed", "all") or args.expand_profile or args.sort != "date"
        email, pubmed_key = _best_effort_email_and_key() if use_settings else ("", "")

        def _queries_for(src_key: str):
            qs = list(prof_queries.get(src_key) or [])
            if (args.query or "").strip():
                if not qs:
                    qs = [args.query.strip()]
                elif args.query.strip() not in qs:
                    qs = [args.query.strip()] + qs
            return qs

        with _open_search_client(email) as client:
            for src_key in selected_sources:
                label = _SOURCE_LABELS[src_key]
                qs = _queries_for(src_key)
                if not qs:
                    continue
                for q in qs:
                    try:
                        if src_key == "arxiv":
                            kw = {"max_results": args.max, "days": args.days, "date_range": date_range}
                            if args.sort != "date":
                                kw["sort"] = args.sort
                            results += client.search_arxiv(q, **kw)
                        elif src_key == "pubmed":
                            kw = {"max_results": args.max, "days": args.days, "date_range": date_range}
                            if args.sort != "date":
                                kw["sort"] = args.sort
                            if pubmed_key:
                                kw["api_key"] = pubmed_key
                            results += client.search_pubmed(q, **kw)
                        elif src_key == "europepmc":
                            results += client.search_europepmc(
                                q, max_results=args.max, days=args.days, date_range=date_range, sort=args.sort,
                            )
                        elif src_key == "preprints":
                            results += client.search_europepmc(
                                q, max_results=args.max, days=args.days, date_range=date_range,
                                preprints_only=True, sort=args.sort,
                            )
                        elif src_key == "openalex":
                            results += client.search_openalex(
                                q, max_results=args.max, days=args.days, date_range=date_range,
                                sort=args.sort, min_citations=args.min_citations, oa_only=args.oa_only,
                            )
                        elif src_key == "s2":
                            results += client.search_s2(
                                q, max_results=args.max, days=args.days, date_range=date_range,
                                min_citations=args.min_citations,
                            )
                    except Exception as e:
                        print(f"⚠️ {label} 检索失败: {e}", file=sys.stderr)
                        if label not in failures:
                            failures.append(label)
        attempted = [_SOURCE_LABELS[k] for k in selected_sources]

    if failures and not results:
        print(f"检索失败（{'/'.join(failures)}），未能获取结果。"
              f"常见原因：网络/代理故障或 API 限流。", file=sys.stderr)
        sys.exit(2)

    did_dedup = bool(results and (args.dedup or args.source == "multi"))
    if did_dedup:
        results = deduplicate_items(results)

    for it in results:
        ck = _in_library(it, index_keys)
        it["in_library"] = ck
        it["in_library_retracted"] = bool(ck and ck in retracted_keys)

    if args.json:
        print(json.dumps({"results": results, "failures": failures},
                         ensure_ascii=False, default=str, indent=2))
        return

    if not results:
        print("没有命中。")
        return
    for i, it in enumerate(results, 1):
        authors = it.get("authors") or []
        author_str = ", ".join(authors[:3]) + (" 等" if len(authors) > 3 else "")
        if it.get("in_library"):
            ret_mark = " ⛔ 已撤稿" if it.get("in_library_retracted") else ""
            lib = f"  📚 已在札记库（{it['in_library']}{ret_mark}）"
        else:
            lib = ""
        pub = it.get("published") or "?"
        rel = f"[{it['relation']}] " if it.get("relation") else ""
        cites = f" | cited:{it['citation_count']}" if it.get("citation_count") else ""
        print(f"\n[{i}] {rel}{it['title']}{lib}")
        print(f"    {it['source']} | {pub} | {it.get('journal') or '-'}{cites} | {author_str}")
        ids = " ".join(filter(None, [
            f"doi:{it['doi']}" if it.get("doi") else None,
            f"arXiv:{it['arxiv_id']}" if it.get("arxiv_id") else None,
            f"PMID:{it['pmid']}" if it.get("pmid") else None,
        ]))
        if ids:
            print(f"    {ids}")
        if it.get("url"):
            print(f"    {it['url']}")
        ab = (it.get("abstract") or "").strip()
        if ab:
            print(f"    {ab if args.abstract else ab[:240] + ('…' if len(ab) > 240 else '')}")
    ok_sources = [s for s in attempted if s not in failures]
    if args.snowball:
        dedup_note = "已合并去重；"
    elif len(ok_sources) > 1:
        dedup_note = f"{'+'.join(ok_sources)} {'已去重' if did_dedup else '未去重'}；"
    else:
        dedup_note = ""
    tail = f"（{'/'.join(failures)} 检索失败已跳过）" if failures else ""
    print(f"\n共 {len(results)} 条（{dedup_note}📚 = 札记库已收录）{tail}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        sys.exit(130)
