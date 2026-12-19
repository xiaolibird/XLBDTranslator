# -*- coding: utf-8 -*-
"""CLI 旧参数兼容与 --dry-run、PDF 边距、launchd 模板、配置模板与札记图例回归测试。"""
import argparse
import os
import plistlib
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document

from src.scholar import cli, docx_builder, notes
from src.scholar.schema import (
    CloseReading,
    CloseReadSection,
    CloseReadSentence,
    FilterDecision,
    PaperMetadata,
    PaperSegment,
    ScholarSettings,
)
from src.utils.logger import logger

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_seg(pid: str, title: str = "Paper", prio: float = 0.8, tag=None) -> PaperSegment:
    cr = (
        CloseReading(
            sections=[
                CloseReadSection(
                    heading="方法与数据",
                    sentences=[CloseReadSentence(text="示例句子。", tag=tag)],
                )
            ]
        )
        if tag
        else None
    )
    return PaperSegment(
        segment_id=1,
        paper_id=pid,
        priority_score=prio,
        metadata=PaperMetadata(paper_id=pid, title=title, authors=["Alice Smith"]),
        filter_decision=FilterDecision(
            paper_id=pid,
            title=title,
            verdict="included",
            decision="INCLUDE",
            stage="llm_judge",
            one_line="测试",
        ),
        close_reading=cr,
    )


def _dummy_args(**overrides):
    parser = argparse.ArgumentParser()
    cli.add_digest_arguments(parser)
    args = parser.parse_args([])
    for k, v in overrides.items():
        setattr(args, k, v)
    return args


# ==================== scholar CLI 参数兼容与 --dry-run ====================


def test_cli_main_routes_legacy_flags_to_digest(monkeypatch):
    seen = {}

    def fake_load(cfg, patch_gemini=False):
        return ScholarSettings()

    def fake_run_digest(args, settings):
        seen["command"] = args.command
        seen["days"] = args.days
        seen["dry_run"] = args.dry_run

    monkeypatch.setattr(cli, "load_scholar_settings", fake_load)
    monkeypatch.setattr(cli, "run_digest", fake_run_digest)
    monkeypatch.setattr(sys, "argv", ["scholar_main.py", "--days", "1", "--dry-run"])

    cli.main()
    assert seen == {"command": "digest", "days": 1, "dry_run": True}


def test_cli_main_routes_no_args_to_digest(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "load_scholar_settings", lambda cfg, patch_gemini=False: ScholarSettings())
    monkeypatch.setattr(cli, "run_digest", lambda args, settings: seen.update(command=args.command))
    monkeypatch.setattr(sys, "argv", ["scholar_main.py"])

    cli.main()
    assert seen == {"command": "digest"}


def test_cli_main_help_uses_top_level_parser(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["scholar_main.py", "-h"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "digest" in out and "deep-research" in out and "zotero" in out


def test_run_digest_dry_run_disables_flags_before_gemini_key_check(monkeypatch):
    settings = ScholarSettings()
    settings.llm.provider = "gemini"
    settings.llm.api_key = None
    settings.processing.translate_abstracts = True
    settings.processing.generate_summary = True
    settings.processing.auto_mark_read = True
    settings.processing.external_sources_enabled = True
    settings.processing.frontier_radar_enabled = True
    settings.processing.zotero_enabled = True

    captured = {}

    class FakeWF:
        def __init__(self, s):
            captured["settings"] = s
            self.date_range = None
            self.allow_note_overwrite = False

        def execute(self):
            return SimpleNamespace(total_emails=0, total_papers=0, segments=[], fields_distribution={})

    monkeypatch.setattr(cli, "ScholarWorkflow", FakeWF)
    monkeypatch.setattr(cli, "preflight_existing_note", lambda wf, mr: None)

    args = _dummy_args(dry_run=True)
    cli.run_digest(args, settings)

    s = captured["settings"]
    assert s.processing.translate_abstracts is False
    assert s.processing.generate_summary is False
    assert s.processing.auto_mark_read is False
    assert s.processing.external_sources_enabled is False
    assert s.processing.frontier_radar_enabled is False
    assert s.processing.zotero_enabled is False
    assert s.processing.filter_mode == "keyword"


def test_cli_main_debug_sets_loguru_stderr_to_debug(monkeypatch):
    captured_handlers = {}
    orig_handlers = dict(logger._core.handlers)

    def fake_run_digest(args, settings):
        captured_handlers.update(logger._core.handlers)

    monkeypatch.setattr(cli, "load_scholar_settings", lambda cfg, patch_gemini=False: ScholarSettings())
    monkeypatch.setattr(cli, "run_digest", fake_run_digest)
    monkeypatch.setattr(sys, "argv", ["scholar_main.py", "--debug", "--dry-run"])

    try:
        cli.main()
        assert any(h._levelno <= 10 for h in captured_handlers.values())
    finally:
        logger.remove()
        logger._core.handlers.update(orig_handlers)


# ==================== PDF --margins 非 Vision 模式生效 ====================


def test_main_allows_margins_when_vision_mode_off(monkeypatch, tmp_path):
    import main as main_mod

    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    env_file = tmp_path / "config.env"
    env_file.write_text(
        "API__TRANSLATOR_PROVIDER=deepseek\n"
        "API__OPENAI_API_KEY=sk-test\n"
        "PROCESSING__BATCH_SIZE=5\n"
        "LOGGING__LOG_LEVEL=INFO\n",
        encoding="utf-8",
    )

    captured = {}

    class FakeWF:
        still_failed_count = 0

        def __init__(self, settings):
            captured["settings"] = settings

        def execute(self):
            pass

    monkeypatch.setattr(main_mod, "setup_logging", lambda s: None)
    monkeypatch.setattr(main_mod, "TranslationWorkflow", FakeWF)
    monkeypatch.setattr(os, "isatty", lambda fd: False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main.py",
            str(pdf),
            "--config",
            str(env_file),
            "--mode",
            "1",
            "--vision-mode",
            "off",
            "--margins",
            "0.12,0.08,0.04,0.06",
            "--no-retain-original",
        ],
    )

    main_mod.main()
    doc = captured["settings"].document
    assert (doc.margin_top, doc.margin_bottom, doc.margin_left, doc.margin_right) == (
        0.12,
        0.08,
        0.04,
        0.06,
    )


def test_readme_margins_doc_says_pdf_only():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "**边距裁切**: (仅 PDF)" in readme
    assert "**边距裁切**: (仅 Vision 模式)" not in readme


# ==================== launchd 模板占位符与安装脚本 ====================


def test_all_launchd_plists_parse_with_plistlib():
    plist_files = sorted((REPO_ROOT / "config" / "launchd").glob("*.plist"))
    assert plist_files
    for p in plist_files:
        data = plistlib.loads(p.read_bytes())
        assert "Label" in data and "ProgramArguments" in data


def test_weekly_ingest_plist_and_installer():
    plist_text = (REPO_ROOT / "config" / "launchd" / "com.xlbd.scholar-weekly-ingest.plist").read_text(
        encoding="utf-8"
    )
    assert "__PYTHON_BIN__" in plist_text
    assert "__REPO_ROOT__" in plist_text
    assert "__LOG_DIR__" in plist_text
    assert "/Users/" not in plist_text

    installer = REPO_ROOT / "scripts" / "install_weekly_ingest.sh"
    assert installer.exists()
    assert bool(installer.stat().st_mode & stat.S_IXUSR)
    res = subprocess.run(["bash", "-n", str(installer)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    script_text = installer.read_text(encoding="utf-8")
    assert "--uninstall" in script_text
    assert "__REPO_ROOT__" in script_text
    assert "__PYTHON_BIN__" in script_text
    assert "__LOG_DIR__" in script_text


def test_readme_and_install_confirm_match_current_jobs():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "| scholar-monthly-backfill |" in readme
    assert "auto_triage.py" in readme
    confirm = (REPO_ROOT / "scripts" / "install_confirm.sh").read_text(encoding="utf-8")
    assert "auto_triage.py" in confirm
    assert "真的弹窗" not in confirm


# ==================== 配置模板与默认值对齐 ====================


def test_scholar_env_template_has_mainline_keys_and_fixed_docs():
    text = (REPO_ROOT / "config" / "scholar.env.template").read_text(encoding="utf-8")
    for key in [
        "LLM__CLOSEREAD_MODEL",
        "LLM__EMBEDDING_MODEL",
        "LLM__EMBEDDING_BASE_URL",
        "PROCESSING__CLOSEREAD_ENABLED",
        "PROCESSING__CLOSEREAD_TOP_N",
        "PROCESSING__CLOSEREAD_DEEP",
        "PROCESSING__CLOSEREAD_MAX_CHARS",
        "PROCESSING__CLOSEREAD_MAX_CHUNKS",
        "PROCESSING__CLOSEREAD_TAIL_MAX_CHARS",
        "PROCESSING__CLOSEREAD_TAIL_MAX_CHUNKS",
        "PROCESSING__PDF_FRACTION_FIX",
        "PROCESSING__FRONTIER_RADAR_ENABLED",
        "PROCESSING__FRONTIER_RADAR_GROUPS",
        "PROCESSING__FRONTIER_RADAR_DAYS",
        "PROCESSING__FRONTIER_RADAR_SOURCE",
        "PROCESSING__FRONTIER_RADAR_MAX_PER_JOURNAL",
        "PROCESSING__FRONTIER_RADAR_EXCLUDE_COMMENTARY",
        "PROCESSING__FRONTIER_RADAR_SUMMARIZE",
        "PROCESSING__FRONTIER_RADAR_MIN_FREQ",
        "PROCESSING__ZOTERO_TRANSLATION_SERVER_URL",
        "PROCESSING__NOTES_EMIT_DOCX",
        "PROCESSING__NOTES_DOCX_CJK_FONT",
        "PROCESSING__FULLTEXT_EXTRA_ROUTES",
        "PROCESSING__FULLTEXT_ROUTE_DELAY",
        "PROCESSING__FULLTEXT_EXTRA_MAX_PER_BATCH",
        "PROCESSING__FULLTEXT_HOST_BREAKER_FAILURES",
    ]:
        assert key in text, f"missing {key}"
    assert "ollama, claude-agent" in text
    assert "updateSession" in text


def test_config_template_and_readme_remove_stale_defaults():
    cfg = (REPO_ROOT / "config" / "config.env.template").read_text(encoding="utf-8")
    assert "DeepSeek Chat" not in cfg
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "API__TRANSLATOR_PROVIDER=deepseek" in readme
    assert "默认翻译引擎" not in readme
    assert "Google Gemini API 密钥。" not in readme


# ==================== Markdown / Docx 札记图例颜色对齐 ====================


def test_notes_and_readme_legend_colors_match_docx_builder():
    md = notes.build_digest_note([_make_seg("p1")], {"p1": "smith2025"})
    assert "紫/蓝/墨绿" in md
    assert "墨绿/紫/蓝" not in md

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "`〔可引用证据〕`紫" in readme
    assert "`〔可反驳观点〕`蓝" in readme
    assert "`〔方法论借鉴〕`墨绿" in readme


def test_docx_legend_only_includes_legacy_tags_when_present(tmp_path):
    new_only = [_make_seg("p1", tag="可引用证据")]
    out_new = docx_builder.build_digest_docx(new_only, {"p1": "s2025a"}, tmp_path / "new.docx")
    legend_new = Document(str(out_new)).paragraphs[2].text
    for t in ("可引用证据", "可反驳观点", "方法论借鉴"):
        assert t in legend_new
    for t in ("方法学创新", "重要发现", "研究背景"):
        assert t not in legend_new

    with_legacy = [_make_seg("p2", tag="重要发现")]
    out_old = docx_builder.build_digest_docx(with_legacy, {"p2": "s2025b"}, tmp_path / "old.docx")
    legend_old = Document(str(out_old)).paragraphs[2].text
    for t in ("可引用证据", "可反驳观点", "方法论借鉴", "方法学创新", "重要发现", "研究背景"):
        assert t in legend_old
