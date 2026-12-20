#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多研究方向 profile 管理 CLI。

用法：
  python scripts/manage_profile.py list
  python scripts/manage_profile.py show [name] [--json]
  python scripts/manage_profile.py use <name>
  python scripts/manage_profile.py create <name> [--standalone] [--from BASE] [--description DESC]
  python scripts/manage_profile.py validate [name]
  python scripts/manage_profile.py diff <name>
"""
import argparse
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

from src.scholar import research_profile as RP  # noqa: E402

TEMPLATE_FILE = RP.PROFILES_DIR / "_template.yaml"


def cmd_list(args) -> int:
    rows = RP.list_profiles()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for r in rows:
        mark = "*" if r["active"] else " "
        mode = "standalone" if r["standalone"] else "overlay"
        err = " [ERR: {}]".format(r["error"]) if r.get("error") else ""
        desc = " — {}".format(r["description"]) if r["description"] else ""
        print("{} {:<20} ({}){}{}".format(mark, r["name"], mode, desc, err))
    return 0


def cmd_show(args) -> int:
    name = args.name or RP.get_active_profile_name()
    try:
        prof = RP.get_profile(name=name)
    except Exception as e:
        print("❌ 加载 profile '{}' 失败: {}".format(name, e), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(prof, ensure_ascii=False, indent=2, default=str))
        return 0
    print("Profile: {} ({})".format(name, "standalone" if prof.get("standalone") else "overlay"))
    if prof.get("description"):
        print("Description: {}".format(prof["description"]))
    print("Interests: {}".format((prof.get("interests") or "").strip()))
    print("Buckets ({}): {}".format(len(prof.get("bucket_labels") or {}), RP.get_bucket_legend_markdown(profile=prof)))
    print("Must-keep buckets: {}".format(RP.get_must_keep_buckets(profile=prof)))
    print("Whitelist terms: {}".format(len(prof.get("whitelist_keywords") or [])))
    print("COVID filter enabled: {}".format(RP.is_covid_filter_enabled(profile=prof)))
    print("Topics file: {}".format(prof.get("topics_file") or "config/topics.yaml"))
    sq = RP.get_search_queries(profile=prof)
    if sq:
        print("Search queries: {}".format({k: len(v) for k, v in sq.items()}))
    return 0


def cmd_use(args) -> int:
    try:
        path = RP.set_active_profile(args.name)
    except Exception as e:
        print("❌ 切换失败: {}".format(e), file=sys.stderr)
        return 1
    print("✅ 已切换激活 profile 为 '{}'（写入 {}）".format(args.name, path))
    return 0


def cmd_create(args) -> int:
    if yaml is None:
        print("❌ 缺少 pyyaml 依赖，无法生成 profile YAML", file=sys.stderr)
        return 2
    try:
        clean = RP._validate_profile_name(args.name)
    except ValueError as e:
        print("❌ {}".format(e), file=sys.stderr)
        return 2
    if clean == RP.DEFAULT_PROFILE_NAME:
        print("❌ 'default' 为保留名称，请直接编辑 config/research_profile.yaml", file=sys.stderr)
        return 2

    RP.PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    out = RP.PROFILES_DIR / "{}.yaml".format(clean)
    if out.exists() and not args.force:
        print("❌ profile 已存在：{}（加 --force 可覆盖）".format(out), file=sys.stderr)
        return 1

    if args.base:
        base_prof = copy.deepcopy(RP.get_profile(name=args.base))
        base_prof["name"] = clean
        base_prof["standalone"] = args.standalone or bool(base_prof.get("standalone"))
        if base_prof["standalone"]:
            base_prof.pop("extends", None)
        elif args.base != RP.DEFAULT_PROFILE_NAME:
            base_prof["extends"] = args.base
        if args.description:
            base_prof["description"] = args.description
        text = yaml.safe_dump(base_prof, allow_unicode=True, sort_keys=False)
    elif args.standalone and TEMPLATE_FILE.exists():
        raw = yaml.safe_load(TEMPLATE_FILE.read_text(encoding="utf-8")) or {}
        raw["name"] = clean
        raw["standalone"] = True
        if args.description:
            raw["description"] = args.description
        text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
    else:
        payload = {
            "name": clean,
            "description": args.description or ("自定义研究方向: " + clean),
            "standalone": bool(args.standalone),
        }
        if args.standalone:
            payload.update({
                "interests": "论文主题：<填写研究目标>。",
                "inclusion_dims": "# 纳入维度\nA. 核心维度：<填写纳入条件>。",
                "exclusion_dims": "# 排除维度\nX1. 不相关方向：<填写排除条件>。",
                "bucket_labels": {"A": "核心方向"},
                "must_keep_buckets": ["A"],
                "whitelist_keywords": ["benchmark"],
                "journal_blacklist_categories": {},
                "journal_screen": {"covid_filter_enabled": False},
            })
        text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)

    out.write_text(text, encoding="utf-8")
    print("✅ 已创建 profile: {}".format(out))
    return 0


def cmd_validate(args) -> int:
    name = args.name or RP.get_active_profile_name()
    errs = RP.validate_profile(name)
    if errs:
        print("❌ profile '{}' 校验未通过:".format(name), file=sys.stderr)
        for err in errs:
            print("  - {}".format(err), file=sys.stderr)
        return 1
    print("✅ profile '{}' 校验通过".format(name))
    return 0


def cmd_diff(args) -> int:
    try:
        base = RP.get_profile(name=RP.DEFAULT_PROFILE_NAME)
        target = RP.get_profile(name=args.name)
    except Exception as e:
        print("❌ 读取失败: {}".format(e), file=sys.stderr)
        return 2
    keys = sorted(set(base.keys()) | set(target.keys()))
    diffs = []
    for k in keys:
        if k in ("name",):
            continue
        bv, tv = base.get(k), target.get(k)
        if bv != tv:
            diffs.append((k, k in base, k in target, bv, tv))
    if args.json:
        print(json.dumps(
            [{"key": k, "in_default": ib, "in_target": it} for k, ib, it, _, _ in diffs],
            ensure_ascii=False, indent=2,
        ))
        return 0
    if not diffs:
        print("profile '{}' 与 'default' 完全一致。".format(args.name))
        return 0
    print("profile '{}' 与 'default' 的差异（{} 个键）：".format(args.name, len(diffs)))
    for k, ib, it, bv, tv in diffs:
        if not ib:
            tag = "[+]"
        elif not it:
            tag = "[-]"
        else:
            tag = "[~]"
        print("  {} {}".format(tag, k))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="管理多研究方向 profile（config/profiles/*.yaml）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="列出全部 profile")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="查看当前或指定 profile 生效配置")
    p_show.add_argument("name", nargs="?", default="")
    p_show.add_argument("--json", action="store_true")
    p_show.set_defaults(func=cmd_show)

    p_use = sub.add_parser("use", help="切换激活的 profile（写入 config/active_profile）")
    p_use.add_argument("name")
    p_use.set_defaults(func=cmd_use)

    p_create = sub.add_parser("create", help="脚手架新建命名 profile")
    p_create.add_argument("name")
    p_create.add_argument("--standalone", action="store_true", help="创建独立领域模板（不继承 default）")
    p_create.add_argument("--from", dest="base", default="", help="基于指定已有 profile 复制/继承")
    p_create.add_argument("--description", default="")
    p_create.add_argument("--force", action="store_true", help="允许覆盖同名文件")
    p_create.set_defaults(func=cmd_create)

    p_val = sub.add_parser("validate", help="校验 profile 完整性")
    p_val.add_argument("name", nargs="?", default="")
    p_val.set_defaults(func=cmd_validate)

    p_diff = sub.add_parser("diff", help="对比指定 profile 与 default 的键差异")
    p_diff.add_argument("name")
    p_diff.add_argument("--json", action="store_true")
    p_diff.set_defaults(func=cmd_diff)

    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
