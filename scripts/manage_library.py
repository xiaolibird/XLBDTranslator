#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""科研文献库策展管理 CLI（管理 paper_meta.json、健康检查、按条件列出与导出 BibTeX）。

用法（仓库根）：
  python scripts/manage_library.py stats [--json]
  python scripts/manage_library.py health [--json]
  python scripts/manage_library.py list [--status active|muted|archived|all] [--tag T] [--project P] [--json]
  python scripts/manage_library.py status <citekey...> --set active|muted|archived
  python scripts/manage_library.py tag <citekey...> [--add T...] [--remove T...]
  python scripts/manage_library.py project <citekey...> <name>
  python scripts/manage_library.py note <citekey> <text>
  python scripts/manage_library.py export-bib [--tag T] [--project P] [--status active|all] [--include-retracted] [--out path]
  python scripts/manage_library.py check-cites <file...> [--json]

check-cites 退出码：0 全部可用；1 存在撤稿或库中缺失的引用键；2 文件不存在。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.scholar import library_ops as LO  # noqa: E402
from src.scholar.paths import repo_path  # noqa: E402


def cmd_stats(args, notes_dir: Path) -> int:
    data = LO.library_stats(notes_dir)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print("Library Stats ({})".format(notes_dir))
    print("  Total index entries: {}".format(data["total_entries"]))
    print("  Keepers: {} | Duplicates: {}".format(data["keepers"], data["duplicates"]))
    print(
        "  Active: {} | Muted: {} | Archived: {} | Retracted: {}".format(
            data["active"], data["muted"], data["archived"], data["retracted"]
        )
    )
    print(
        "  Tagged: {} | Priority overrides: {} | Noted: {}".format(
            data["tagged_papers"], data["priority_overrides"], data["noted_papers"]
        )
    )
    if data["projects"]:
        print("  Projects: {}".format(", ".join("{} ({})".format(k, v) for k, v in data["projects"].items())))
    if data["tags"]:
        top = list(data["tags"].items())[:10]
        print("  Tags: {}".format(", ".join("{} ({})".format(k, v) for k, v in top)))
    return 0


def cmd_health(args, notes_dir: Path) -> int:
    report = LO.audit_library_health(notes_dir)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    print("Library Health ({})".format(notes_dir))
    print(
        "  Entries: {} (keepers {}, duplicates {})".format(
            report["total_entries"], report["keepers"], report["duplicates"]
        )
    )
    print(
        "  Curation: active {}, muted {}, archived {}, retracted {}".format(
            report["active"], report["muted"], report["archived"], report["retracted"]
        )
    )
    print(
        "  Metadata gaps (non-retracted keepers): missing_abstract {}, missing_doi {}".format(
            report["missing_abstract"], report["missing_doi"]
        )
    )
    if report["retracted_citekeys"]:
        print("  Retracted citekeys: {}".format(", ".join(report["retracted_citekeys"])))
    if report["duplicate_citekeys"]:
        print("  Duplicate citekeys ({}): {}".format(
            len(report["duplicate_citekeys"]), ", ".join(report["duplicate_citekeys"][:10])
        ))
    if report["stale_meta_keys"]:
        print("  Stale paper_meta keys ({}): {}".format(
            len(report["stale_meta_keys"]), ", ".join(report["stale_meta_keys"])
        ))
    return 0


def cmd_list(args, notes_dir: Path) -> int:
    papers, _ = LO._read_index_papers(notes_dir)
    meta = LO.load_paper_meta(notes_dir)
    matched = LO.filter_citekeys(
        papers,
        meta,
        status=args.status,
        tags=args.tag or None,
        project=args.project,
        include_retracted=args.include_retracted,
    )
    rows: List[Dict[str, Any]] = []
    for entry in matched:
        ck = entry["citekey"]
        cmeta = LO.get_paper_meta(meta, ck)
        rows.append({
            "citekey": ck,
            "title": entry.get("title") or "",
            "year": entry.get("year"),
            "doi": entry.get("doi") or "",
            "status": cmeta["status"],
            "tags": cmeta["tags"],
            "project": cmeta["project"],
            "priority_override": cmeta["priority_override"],
            "note": cmeta["note"],
            "retracted": LO.is_entry_retracted(entry),
        })

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    if not rows:
        print("(no matching papers)")
        return 0
    for r in rows:
        extras = []
        if r["tags"]:
            extras.append("tags=" + ",".join(r["tags"]))
        if r["project"]:
            extras.append("project=" + r["project"])
        if r["priority_override"]:
            extras.append("priority=" + r["priority_override"])
        if r["retracted"]:
            extras.append("RETRACTED")
        suffix = " [{}]".format("; ".join(extras)) if extras else ""
        yr = " ({})".format(r["year"]) if r["year"] else ""
        print("[{}] {}{} — {}{}".format(r["status"], r["citekey"], yr, r["title"], suffix))
    return 0


def cmd_status(args, notes_dir: Path) -> int:
    LO.set_status(notes_dir, args.citekeys, args.target_status)
    print("Updated status={} for {} paper(s): {}".format(
        args.target_status, len(args.citekeys), ", ".join(args.citekeys)
    ))
    return 0


def cmd_tag(args, notes_dir: Path, parser: argparse.ArgumentParser) -> int:
    to_add = list(args.add or [])
    to_remove = list(args.remove or [])
    if not to_add and not to_remove:
        parser.error("tag requires at least one of --add or --remove")
    if to_add:
        LO.add_tags(notes_dir, args.citekeys, to_add)
    if to_remove:
        LO.remove_tags(notes_dir, args.citekeys, to_remove)
    print("Updated tags for {} paper(s): {}".format(len(args.citekeys), ", ".join(args.citekeys)))
    return 0


def cmd_project(args, notes_dir: Path) -> int:
    LO.set_project(notes_dir, args.citekeys, args.name)
    print("Assigned project={!r} for {} paper(s): {}".format(
        args.name, len(args.citekeys), ", ".join(args.citekeys)
    ))
    return 0


def cmd_note(args, notes_dir: Path) -> int:
    LO.set_note(notes_dir, args.citekey, args.text)
    print("Updated note for {}".format(args.citekey))
    return 0


def cmd_export_bib(args, notes_dir: Path) -> int:
    bib = LO.export_filtered_bib(
        notes_dir,
        tags=args.tag or None,
        project=args.project,
        status=args.status,
        include_retracted=args.include_retracted,
    )
    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(bib, encoding="utf-8")
        print("Wrote BibTeX to {}".format(out_path))
    else:
        sys.stdout.write(bib)
    return 0


def cmd_check_cites(args, notes_dir: Path) -> int:
    try:
        report = LO.check_manuscript_cites(notes_dir, args.files)
    except FileNotFoundError as exc:
        print("Error: file not found: {}".format(exc), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        summary = report["summary"]
        print("Citation Check ({} files, {} citekeys)".format(
            len(report["files"]), len(report["citations"])))
        print("  " + " | ".join("{} {}".format(k, v) for k, v in summary.items()))
        for rec in report["citations"]:
            if rec["status"] == "ok":
                continue
            extra = ""
            if rec["status"] == "duplicate":
                extra = " -> keeper {}".format(rec.get("keeper") or "?")
            print("  [{}] {}{} ({})".format(
                rec["status"], rec["citekey"], extra, ", ".join(rec["files"])))
    return 1 if report["failed"] else 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--notes-dir",
        default=argparse.SUPPRESS,
        help="Notes directory containing literature_index.json and paper_meta.json",
    )

    ap = argparse.ArgumentParser(
        description="Manage paper_meta.json curation metadata and export filtered BibTeX"
    )
    ap.add_argument(
        "--notes-dir",
        default="output/scholar_notes",
        help="Notes directory (default: output/scholar_notes)",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_stats = sub.add_parser("stats", parents=[common], help="Show library curation statistics")
    p_stats.add_argument("--json", action="store_true")

    p_health = sub.add_parser("health", parents=[common], help="Audit library index and metadata health")
    p_health.add_argument("--json", action="store_true")

    p_list = sub.add_parser("list", parents=[common], help="List curated papers")
    p_list.add_argument(
        "--status",
        default="active",
        choices=["active", "muted", "archived", "all"],
    )
    p_list.add_argument("--tag", action="extend", nargs="+", default=[])
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--include-retracted", action="store_true")
    p_list.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status", parents=[common], help="Set curation status for citekeys")
    p_status.add_argument("citekeys", nargs="+")
    p_status.add_argument(
        "--set",
        required=True,
        dest="target_status",
        choices=["active", "muted", "archived"],
    )

    p_tag = sub.add_parser("tag", parents=[common], help="Add or remove tags for citekeys")
    p_tag.add_argument("citekeys", nargs="+")
    p_tag.add_argument("--add", action="extend", nargs="+", default=[])
    p_tag.add_argument("--remove", action="extend", nargs="+", default=[])

    p_proj = sub.add_parser("project", parents=[common], help="Assign project to citekeys")
    p_proj.add_argument("citekeys", nargs="+")
    p_proj.add_argument("name")

    p_note = sub.add_parser("note", parents=[common], help="Set curation note on a citekey")
    p_note.add_argument("citekey")
    p_note.add_argument("text")

    p_bib = sub.add_parser("export-bib", parents=[common], help="Export filtered BibTeX entries")
    p_bib.add_argument("--tag", action="extend", nargs="+", default=[])
    p_bib.add_argument("--project", default=None)
    p_bib.add_argument(
        "--status",
        default="active",
        choices=["active", "muted", "archived", "all"],
    )
    p_bib.add_argument("--include-retracted", action="store_true")
    p_bib.add_argument("--out", default=None)

    p_cites = sub.add_parser(
        "check-cites", parents=[common],
        help="Check manuscript citekeys (Markdown @key / LaTeX \\cite) against the library",
    )
    p_cites.add_argument("files", nargs="+")
    p_cites.add_argument("--json", action="store_true")

    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    notes_dir = repo_path(args.notes_dir)

    try:
        if args.cmd == "stats":
            return cmd_stats(args, notes_dir)
        if args.cmd == "health":
            return cmd_health(args, notes_dir)
        if args.cmd == "list":
            return cmd_list(args, notes_dir)
        if args.cmd in {"status", "tag", "project", "note"}:
            LO.validate_keeper_citekeys(notes_dir, args.citekey if args.cmd == "note" else args.citekeys)
        if args.cmd == "status":
            return cmd_status(args, notes_dir)
        if args.cmd == "tag":
            return cmd_tag(args, notes_dir, ap)
        if args.cmd == "project":
            return cmd_project(args, notes_dir)
        if args.cmd == "note":
            return cmd_note(args, notes_dir)
        if args.cmd == "export-bib":
            return cmd_export_bib(args, notes_dir)
        if args.cmd == "check-cites":
            return cmd_check_cites(args, notes_dir)
    except ValueError as exc:
        print("Error: {}".format(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
