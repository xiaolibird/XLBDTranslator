# -*- coding: utf-8 -*-
"""医学顶刊（NEJM / Lancet / JAMA / BMJ）及医学信息学核心刊前沿概念雷达。

支持：
1. 读取 `config/journal_watch.yaml` 分组刊库（主刊 / AI 数字健康子刊 / 专科子刊 / ICU 核心刊 / JCR Medical Informatics Top 20）；
2. 经 PubMed（ISSN/[ta]）或 OpenAlex（ISSN）抓取时间窗论文，区分原创研究与社论/评论体裁；
3. 从 MeSH / OpenAlex concepts（及未标引新文的标题关键短语）提取前沿概念，按跨刊共识数、
   出现频次与相对基线窗增速排序；
4. 产出结构化报告与 Markdown 简报，可选 `--summarize` 接入 LLM 综合解读。
"""
from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

from .academic_search import (
    AcademicSearchClient,
    _canonical_doi,
    _norm_title_dedup,
    deduplicate_items,
)
from .notes_index import INDEX_JSON
from .paths import repo_path
from ..utils.logger import get_logger

logger = get_logger("frontier_radar")

WATCH_FILE = repo_path("config/journal_watch.yaml")

_DEFAULT_COMMENTARY_TYPES = frozenset({
    "editorial", "comment", "letter", "news", "interview",
    "published erratum", "perspective", "viewpoint", "personal narrative",
})

_TITLE_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "between", "by", "during", "for",
    "from", "in", "into", "is", "it", "its", "of", "on", "or", "over", "that",
    "the", "their", "this", "to", "under", "using", "via", "with", "within",
    "without", "among", "after", "before", "versus", "vs", "analysis", "study",
    "trial", "randomized", "controlled", "patients", "patient", "effect",
    "effects", "outcomes", "outcome", "clinical", "association", "risk",
    "new", "case", "report", "review", "update", "data", "based", "model",
    "models", "care", "health", "hospital", "mortality", "management",
})


def load_watch_config(path: Optional[Path] = None) -> Dict[str, Any]:
    p = Path(path) if path is not None else WATCH_FILE
    if yaml is None or not p.exists():
        return {"groups": {}, "commentary_pub_types": [], "generic_mesh_stopwords": []}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return {"groups": {}, "commentary_pub_types": [], "generic_mesh_stopwords": []}
    return data


def list_watch_groups(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    c = cfg if cfg is not None else load_watch_config()
    groups = c.get("groups") or {}
    out: List[Dict[str, Any]] = []
    for key, g in groups.items():
        if not isinstance(g, dict):
            continue
        journals = g.get("journals") or []
        out.append({
            "group": key,
            "description": str(g.get("description") or ""),
            "count": len(journals),
            "journals": [j.get("name") for j in journals if isinstance(j, dict) and j.get("name")],
        })
    return out


def select_journals(
    cfg: Dict[str, Any],
    *,
    groups: Optional[Sequence[str]] = None,
    all_groups: bool = False,
) -> List[Dict[str, Any]]:
    group_map = cfg.get("groups") or {}
    if all_groups:
        chosen = list(group_map.keys())
    elif groups:
        chosen = list(groups)
    else:
        chosen = ["big4_flagship"]

    unknown = [g for g in chosen if g not in group_map]
    if unknown:
        raise ValueError("未知关注组: {}（可用: {}）".format(unknown, list(group_map.keys())))

    seen_names = set()
    selected: List[Dict[str, Any]] = []
    for g in chosen:
        for j in (group_map[g].get("journals") or []):
            if not isinstance(j, dict) or not j.get("name"):
                continue
            key = j["name"].strip().lower()
            if key in seen_names:
                continue
            seen_names.add(key)
            entry = dict(j)
            entry.setdefault("watch_group", g)
            selected.append(entry)
    return selected


def _load_library_lookup(index_path: Optional[Path] = None) -> Dict[str, Tuple[str, bool]]:
    """返回 canonical key -> (citekey, retracted) 映射，供前沿论文标注是否已在库。"""
    p = index_path or repo_path("output/scholar_notes") / INDEX_JSON
    lookup: Dict[str, Tuple[str, bool]] = {}
    if not p.exists():
        return lookup
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        papers = (data.get("papers") if isinstance(data, dict) else None) or []
        entries = papers.values() if isinstance(papers, dict) else papers
        for e in sorted((x for x in entries if isinstance(x, dict)), key=lambda x: not x.get("duplicate_of")):
            ck = str(e.get("citekey") or "").strip()
            if not ck:
                continue
            ret = bool(e.get("retracted") or str(e.get("status") or "").upper() == "RETRACTED")
            d = _canonical_doi(e.get("doi"))
            if d:
                lookup["doi:" + d] = (ck, ret)
            if e.get("pmid"):
                lookup["pmid:" + str(e["pmid"]).strip()] = (ck, ret)
            nt = _norm_title_dedup(e.get("title"))
            if len(nt) >= 12:
                lookup["title:" + nt] = (ck, ret)
    except Exception as e:
        logger.warning("读取文献索引失败，前沿论文不标注是否已在库（{}）: {}".format(p, e))
        return {}
    return lookup


def _match_in_library(it: Dict[str, Any], lookup: Dict[str, Tuple[str, bool]]) -> Tuple[Optional[str], bool]:
    d = _canonical_doi(it.get("doi"))
    if d and ("doi:" + d) in lookup:
        return lookup["doi:" + d]
    p = str(it.get("pmid") or "").strip()
    if p and ("pmid:" + p) in lookup:
        return lookup["pmid:" + p]
    nt = _norm_title_dedup(it.get("title"))
    if len(nt) >= 12 and ("title:" + nt) in lookup:
        return lookup["title:" + nt]
    return None, False


def _pubmed_journal_query(j: Dict[str, Any]) -> str:
    issns = [str(x).strip() for x in (j.get("issns") or []) if str(x).strip()]
    parts = ['"{}"[is]'.format(i) for i in issns]
    ta = (j.get("pubmed_ta") or "").strip()
    if ta:
        parts.append('"{}"[ta]'.format(ta))
    elif j.get("name"):
        parts.append('"{}"[Journal]'.format(j["name"]))
    return "(" + " OR ".join(parts) + ")"


class JournalPaperList(list):
    """`fetch_journal_papers` 的返回值：论文列表，另带 `failed_journals`（本次抓取失败的期刊名）。"""

    def __init__(self, items: Iterable[Dict[str, Any]] = (), failed_journals: Iterable[str] = ()):
        super().__init__(items)
        self.failed_journals: List[str] = list(failed_journals)


def fetch_journal_papers(
    journals: Sequence[Dict[str, Any]],
    date_range: Tuple[date, date],
    *,
    source: str = "pubmed",
    client: Optional[AcademicSearchClient] = None,
    max_per_journal: int = 150,
    exclude_commentary: bool = False,
    commentary_pub_types: Optional[Iterable[str]] = None,
    email: str = "",
    index_path: Optional[Path] = None,
    datetype: str = "edat",
) -> List[Dict[str, Any]]:
    """从指定顶刊集合抓取时间窗论文并标注刊群与体裁。

    抓取失败的期刊跳过，名单记在返回值的 `failed_journals` 上（`compute_frontier_report` 会带进报告）。
    """
    c_types = {str(t).strip().lower() for t in (commentary_pub_types or _DEFAULT_COMMENTARY_TYPES) if t}
    lib_lookup = _load_library_lookup(index_path)

    own_client = client is None
    cli = client or AcademicSearchClient(email=email)
    raw_items: List[Dict[str, Any]] = []
    failed: List[str] = []
    try:
        for j in journals:
            jname = str(j.get("name") or "")
            family = str(j.get("family") or jname)
            issns = [str(x).strip() for x in (j.get("issns") or []) if str(x).strip()]
            try:
                if source == "openalex":
                    hits = cli.search_openalex(
                        query="",
                        max_results=max_per_journal,
                        date_range=date_range,
                        sort="date",
                        issns=issns or None,
                    )
                else:
                    q = _pubmed_journal_query(j)
                    hits = cli.search_pubmed(
                        q,
                        max_results=max_per_journal,
                        date_range=date_range,
                        sort="date",
                        datetype=datetype,
                    )
            except Exception as e:
                logger.warning("抓取期刊 {} 失败（跳过）: {}".format(jname, e))
                failed.append(jname)
                continue

            for h in hits:
                it = dict(h)
                it["watch_journal"] = jname
                it["journal_family"] = family
                if not it.get("journal"):
                    it["journal"] = jname
                pts = {str(pt).strip().lower() for pt in (it.get("pub_types") or []) if pt}
                is_comm = bool(pts & c_types)
                it["is_commentary"] = is_comm
                ck, is_ret = _match_in_library(it, lib_lookup)
                it["in_library"] = ck
                it["in_library_retracted"] = is_ret
                if exclude_commentary and is_comm:
                    continue
                raw_items.append(it)
    finally:
        if own_client:
            try:
                cli.__exit__(None, None, None)
            except Exception:
                pass

    return JournalPaperList(deduplicate_items(raw_items), failed)


def _extract_title_ngrams(title: str) -> List[str]:
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", (title or ""))
    clean: List[str] = []
    for t in tokens:
        low = t.lower().strip("-")
        if low in _TITLE_STOPWORDS or len(low) <= 2:
            continue
        clean.append(low)
    out: List[str] = []
    for n in (2, 3):
        for i in range(len(clean) - n + 1):
            phrase = " ".join(clean[i:i + n])
            if phrase not in out:
                out.append(phrase)
    return out[:6]


def extract_concepts(
    papers: Sequence[Dict[str, Any]],
    *,
    stopwords: Optional[Iterable[str]] = None,
    include_title_phrases: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """从论文的 MeSH / OpenAlex concepts（及未标引标题短语）提取概念倒排。"""
    sw = {str(s).strip().lower() for s in (stopwords or ()) if str(s).strip()}
    concept_map: Dict[str, Dict[str, Any]] = {}

    for paper in papers:
        per_paper: Dict[str, str] = {}
        structured = list(paper.get("mesh_terms") or []) + list(paper.get("concepts") or [])
        for raw_term in structured:
            label = re.sub(r"\s+", " ", str(raw_term or "")).strip()
            if not label:
                continue
            key = label.lower()
            if key in sw or len(key) < 3:
                continue
            per_paper.setdefault(key, label)

        if include_title_phrases and len(per_paper) < 2:
            for phrase in _extract_title_ngrams(paper.get("title") or ""):
                if phrase in sw:
                    continue
                per_paper.setdefault(phrase, phrase)

        for key, label in per_paper.items():
            slot = concept_map.get(key)
            if slot is None:
                slot = {"label": label, "papers": []}
                concept_map[key] = slot
            slot["papers"].append(paper)

    return concept_map


def compute_frontier_report(
    recent_papers: Sequence[Dict[str, Any]],
    baseline_papers: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    top_n: int = 25,
    min_freq: int = 2,
    date_range: Optional[Tuple[date, date]] = None,
    baseline_days: int = 0,
    stopwords: Optional[Iterable[str]] = None,
    failed_journals: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """统计前沿热点概念、跨顶刊共识主题与代表性论文。

    failed_journals 缺省取当前窗口和基线窗口抓取失败的期刊并集。
    """
    if failed_journals is None:
        failed_journals = list(dict.fromkeys(
            journal for papers in (recent_papers, baseline_papers)
            for journal in getattr(papers, "failed_journals", ())))
    recent_map = extract_concepts(recent_papers, stopwords=stopwords, include_title_phrases=True)
    base_map = (
        extract_concepts(baseline_papers or [], stopwords=stopwords, include_title_phrases=True)
        if baseline_papers
        else {}
    )
    n_recent = max(len(recent_papers), 1)
    n_base = max(len(baseline_papers or []), 1) if baseline_papers else 0

    concepts_ranked: List[Dict[str, Any]] = []
    for key, info in recent_map.items():
        plist = info["papers"]
        cnt = len(plist)
        if cnt < min_freq:
            continue
        families = sorted({str(p.get("journal_family") or p.get("watch_journal") or "other") for p in plist})
        journals = sorted({str(p.get("watch_journal") or p.get("journal") or "") for p in plist if p.get("watch_journal") or p.get("journal")})
        comm_cnt = sum(1 for p in plist if p.get("is_commentary"))
        res_cnt = cnt - comm_cnt

        base_cnt = len((base_map.get(key) or {}).get("papers") or []) if base_map else 0
        growth_ratio: Optional[float] = None
        if n_base > 0:
            r_rate = cnt / n_recent
            b_rate = base_cnt / n_base
            growth_ratio = round((r_rate + 0.005) / (b_rate + 0.005), 2)

        # 排序分：跨刊群共识 > 频次 > 相对增速
        score = len(families) * 10.0 + cnt * 2.0 + (min(growth_ratio, 10.0) if growth_ratio else 0.0)
        samples = sorted(
            plist,
            key=lambda p: (bool(not p.get("is_commentary")), int(p.get("citation_count") or 0), str(p.get("published") or "")),
            reverse=True,
        )[:5]
        concepts_ranked.append({
            "key": key,
            "concept": info["label"],
            "count": cnt,
            "baseline_count": base_cnt if baseline_papers is not None else None,
            "growth_ratio": growth_ratio,
            "families": families,
            "cross_family_score": len(families),
            "journals": journals,
            "research_count": res_cnt,
            "commentary_count": comm_cnt,
            "score": round(score, 2),
            "sample_papers": [
                {
                    "title": s.get("title"),
                    "journal": s.get("watch_journal") or s.get("journal"),
                    "family": s.get("journal_family"),
                    "published": str(s.get("published") or ""),
                    "doi": s.get("doi"),
                    "url": s.get("url"),
                    "is_commentary": bool(s.get("is_commentary")),
                    "in_library": s.get("in_library"),
                }
                for s in samples
            ],
        })

    concepts_ranked.sort(key=lambda c: (-c["cross_family_score"], -c["count"], -(c["growth_ratio"] or 0.0), c["concept"]))
    hot = concepts_ranked[:top_n]
    cross_themes = [c for c in hot if c["cross_family_score"] >= 2]

    by_family = dict(Counter(str(p.get("journal_family") or "other") for p in recent_papers))
    by_journal = dict(Counter(str(p.get("watch_journal") or p.get("journal") or "unknown") for p in recent_papers))

    notable = sorted(
        recent_papers,
        key=lambda p: (
            int(not p.get("is_commentary")),
            int(p.get("citation_count") or 0),
            len(p.get("mesh_terms") or p.get("concepts") or []),
            str(p.get("published") or ""),
        ),
        reverse=True,
    )[:20]

    return {
        "date_range": [date_range[0].isoformat(), date_range[1].isoformat()] if date_range else None,
        "baseline_days": baseline_days,
        "total_papers": len(recent_papers),
        "research_papers": sum(1 for p in recent_papers if not p.get("is_commentary")),
        "commentary_papers": sum(1 for p in recent_papers if p.get("is_commentary")),
        "by_family": by_family,
        "by_journal": by_journal,
        "failed_journals": list(failed_journals),
        "hot_concepts": hot,
        "cross_journal_themes": cross_themes,
        "notable_papers": [
            {
                "title": p.get("title"),
                "journal": p.get("watch_journal") or p.get("journal"),
                "family": p.get("journal_family"),
                "published": str(p.get("published") or ""),
                "doi": p.get("doi"),
                "pmid": p.get("pmid"),
                "url": p.get("url"),
                "citation_count": int(p.get("citation_count") or 0),
                "is_commentary": bool(p.get("is_commentary")),
                "in_library": p.get("in_library"),
                "in_library_retracted": bool(p.get("in_library_retracted")),
            }
            for p in notable
        ],
    }


def summarize_frontier(
    report: Dict[str, Any],
    llm,
    *,
    model: Optional[str] = None,
    research_interests: str = "",
) -> str:
    """可选 LLM 综合解读前沿概念报告。"""
    concepts_txt = "\n".join(
        "- {concept}（{count} 篇，跨刊群 {cross_family_score}: {fams}；增速 {gr}）".format(
            fams="/".join(c["families"]),
            gr="{}x".format(c["growth_ratio"]) if c.get("growth_ratio") else "n/a",
            **c,
        )
        for c in (report.get("hot_concepts") or [])[:15]
    )
    titles_txt = "\n".join(
        "- [{} | {}] {}".format(p.get("journal") or "?", p.get("published") or "?", p.get("title") or "")
        for p in (report.get("notable_papers") or [])[:15]
    )
    prompt = (
        "你是一名医学信息学与临床方法学情报分析员。\n"
        "研究者当前方向：{interests}\n\n"
        "以下是近期医学顶刊及医学信息学核心刊（NEJM/Lancet/JAMA/BMJ 及其子刊、JCR Medical Informatics 核心刊）检索汇总（共 {total} 篇）：\n\n"
        "## 热点概念\n{concepts}\n\n"
        "## 代表文献\n{titles}\n\n"
        "请用中文简明输出（不超过 500 字）：\n"
        "1. 当前顶刊与医学信息学期刊跨刊共识的 2-4 个前沿主题；\n"
        "2. 值得研究者关注的方法学/临床研究动向；\n"
        "3. 对照研究主线可借鉴或警惕之处。"
    ).format(
        interests=research_interests or "（未限定）",
        total=report.get("total_papers", 0),
        concepts=concepts_txt or "（无高频概念）",
        titles=titles_txt or "（无代表文献）",
    )
    return str(llm.call(prompt, model=model, max_tokens=1500)).strip()


def render_radar_markdown(report: Dict[str, Any], summary: Optional[str] = None) -> str:
    dr = report.get("date_range") or ["?", "?"]
    lines = [
        "# 医学顶刊与医学信息学前沿概念雷达（{} → {}）".format(dr[0], dr[1]),
        "",
        "- 样本总数：**{}** 篇（研究论著/综述 {} 篇 · 社论/观点/来信 {} 篇）".format(
            report.get("total_papers", 0),
            report.get("research_papers", 0),
            report.get("commentary_papers", 0),
        ),
        "- 刊群分布：{}".format(
            " · ".join("{}: {}".format(k, v) for k, v in sorted((report.get("by_family") or {}).items()))
            or "无"
        ),
    ]
    failed = report.get("failed_journals") or []
    if failed:
        lines.append("- ⚠️ 抓取失败、未计入统计的期刊（{}）：{}".format(len(failed), " · ".join(failed)))
    lines.append("")
    if summary:
        lines += ["## LLM 前沿综合解读", "", summary.strip(), ""]

    cross = report.get("cross_journal_themes") or []
    lines += ["## 跨刊共识主题（≥2 个刊群共同出现）", ""]
    if not cross:
        lines.append("当前窗口内未出现跨越多个刊群的高频概念。")
    else:
        for c in cross[:12]:
            gr = " · 增速 {}x".format(c["growth_ratio"]) if c.get("growth_ratio") else ""
            lines.append("- **{}**：{} 篇（刊群：{}；研究 {} / 观点 {}{}）".format(
                c["concept"], c["count"], " / ".join(c["families"]),
                c["research_count"], c["commentary_count"], gr,
            ))
    lines.append("")

    hot = report.get("hot_concepts") or []
    lines += ["## 热点概念排行", "", "| 概念 | 篇数 | 刊群数 | 刊群 | 研究/观点 | 增速 |", "|---|---:|---:|---|---|---:|"]
    for c in hot:
        gr = "{}x".format(c["growth_ratio"]) if c.get("growth_ratio") is not None else "-"
        lines.append("| {} | {} | {} | {} | {}/{} | {} |".format(
            c["concept"], c["count"], c["cross_family_score"],
            ",".join(c["families"]), c["research_count"], c["commentary_count"], gr,
        ))
    lines.append("")

    notable = report.get("notable_papers") or []
    lines += ["## 代表性文献", ""]
    for i, p in enumerate(notable[:15], 1):
        kind = "[观点/评论]" if p.get("is_commentary") else "[研究]"
        lib = ""
        if p.get("in_library"):
            lib = " 📚已在库({}{})".format(
                p["in_library"], " ⛔已撤稿" if p.get("in_library_retracted") else ""
            )
        doi_str = " · doi:{}".format(p["doi"]) if p.get("doi") else ""
        lines.append("{}. {} **{}** — {} ({}){}{}".format(
            i, kind, p.get("title") or "", p.get("journal") or "?",
            p.get("published") or "?", doi_str, lib,
        ))
    lines.append("")
    return "\n".join(lines)
