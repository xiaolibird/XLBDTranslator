#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""医学顶刊（NEJM / Lancet / JAMA / BMJ）及医学信息学核心刊前沿热点雷达 CLI。

用法示例：
  python scripts/frontier_radar.py --list
  python scripts/frontier_radar.py --group big4_flagship --days 90
  python scripts/frontier_radar.py --group big4_flagship --group med_informatics_top20 --days 60 --baseline-days 180
  python scripts/frontier_radar.py --all-groups --source openalex --exclude-commentary --json
"""
import argparse
from datetime import date, timedelta
import json
import math
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.scholar import frontier_radar as FR                  # noqa: E402
from src.scholar.paths import repo_path                       # noqa: E402
from src.scholar.research_profile import (                    # noqa: E402
    apply_profile_arg,
    get_default_research_interests,
)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="医学顶刊及其子刊与 JCR Medical Informatics 核心刊前沿热点雷达（NEJM / Lancet / JAMA / BMJ / MedInfo Top 20）",
    )
    ap.add_argument("--list", action="store_true", help="列出 config/journal_watch.yaml 里的刊群与期刊后退出")
    ap.add_argument("--watch-config", default="", help="自定义关注期刊 YAML 路径")
    ap.add_argument("--group", action="append", default=[],
                    help="选择关注刊群（可重复或逗号分隔，默认 big4_flagship）")
    ap.add_argument("--all-groups", action="store_true", help="纳入全部配置的刊群")
    ap.add_argument("--days", type=int, default=90, help="统计最近 N 天前沿窗口（默认 90）")
    ap.add_argument("--baseline-days", type=int, default=0,
                    help="可选基线比较窗口天数（接在当前窗口之前，>0 时计算概念增速）")
    ap.add_argument("--max-per-journal", type=int, default=150, help="每本刊最大抓取数（默认 150）")
    ap.add_argument("--source", choices=["pubmed", "openalex"], default="pubmed",
                    help="检索后端：pubmed（默认，带 MeSH）或 openalex（带概念与被引）")
    ap.add_argument("--top-concepts", type=int, default=25, help="输出热点概念上限（默认 25）")
    ap.add_argument("--min-freq", type=int, default=2, help="入榜最小出现篇数（默认 2）")
    ap.add_argument("--exclude-commentary", action="store_true",
                    help="排除社论/来信/评论，只统计原创研究与综述")
    ap.add_argument("--summarize", action="store_true", help="调用 LLM 生成前沿简报解读")
    ap.add_argument("--profile", default="", help="激活研究方向 profile（供 --summarize 对照研究主线）")
    ap.add_argument("--config", default="config/scholar.env", help="配置路径（取 email / LLM 设置）")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    ap.add_argument("--out", default="", help="把 Markdown 或 JSON 简报落盘到指定路径")
    args = ap.parse_args(argv)

    if args.profile:
        try:
            apply_profile_arg(args.profile)
        except (ValueError, FileNotFoundError) as e:
            print("❌ {}".format(e), file=sys.stderr)
            return 2

    cfg = FR.load_watch_config(repo_path(args.watch_config) if args.watch_config else None)
    if args.list:
        for g in FR.list_watch_groups(cfg):
            print("{:<18} ({:>2} 刊) — {}".format(g["group"], g["count"], g["description"]))
            for j in g["journals"]:
                print("    - {}".format(j))
        return 0

    raw_groups = []
    for item in args.group:
        raw_groups.extend([p.strip() for p in item.split(",") if p.strip()])
    try:
        journals = FR.select_journals(cfg, groups=raw_groups or None, all_groups=args.all_groups)
    except ValueError as e:
        print("❌ {}".format(e), file=sys.stderr)
        return 2

    email = ""
    settings = None
    try:
        from src.scholar.settings import load_scholar_settings
        settings = load_scholar_settings(args.config, require=False)
        email = getattr(settings.processing, "external_email", "") or ""
    except Exception:
        pass

    today = date.today()
    recent_range = (today - timedelta(days=max(1, args.days)), today)
    commentary_types = cfg.get("commentary_pub_types") or None
    stopwords = cfg.get("generic_mesh_stopwords") or None

    recent_papers = FR.fetch_journal_papers(
        journals, recent_range,
        source=args.source,
        max_per_journal=args.max_per_journal,
        exclude_commentary=args.exclude_commentary,
        commentary_pub_types=commentary_types,
        email=email,
    )

    baseline_papers = None
    if args.baseline_days > 0:
        b_end = recent_range[0] - timedelta(days=1)
        b_start = b_end - timedelta(days=max(1, args.baseline_days))
        baseline_limit = max(args.max_per_journal,
                             math.ceil(args.max_per_journal * args.baseline_days / max(1, args.days)))
        baseline_papers = FR.fetch_journal_papers(
            journals, (b_start, b_end),
            source=args.source,
            max_per_journal=baseline_limit,
            exclude_commentary=args.exclude_commentary,
            commentary_pub_types=commentary_types,
            email=email,
        )

    report = FR.compute_frontier_report(
        recent_papers,
        baseline_papers=baseline_papers,
        top_n=args.top_concepts,
        min_freq=args.min_freq,
        date_range=recent_range,
        baseline_days=args.baseline_days,
        stopwords=stopwords,
    )

    summary_txt = None
    if args.summarize and report.get("total_papers", 0) > 0:
        from src.scholar.llm_client import LLMClient
        from src.scholar.schema import ScholarSettings
        st = settings or ScholarSettings()
        cli = LLMClient(st.llm)
        try:
            summary_txt = FR.summarize_frontier(
                report, cli, model=st.llm.filter_model or st.llm.model,
                research_interests=get_default_research_interests(),
            )
            report["summary"] = summary_txt
        finally:
            cli.close()

    output_text = (
        json.dumps(report, ensure_ascii=False, indent=2, default=str)
        if args.json
        else FR.render_radar_markdown(report, summary=summary_txt)
    )
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(output_text, encoding="utf-8")
        print("已写入 {}".format(out_p))
    else:
        print(output_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
