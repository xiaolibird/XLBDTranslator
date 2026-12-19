# -*- coding: utf-8 -*-
"""Contract checks for Scholar skill docs, symlinks, CLI flags, and book verify gate."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import book_digest
from src.scholar import book_ingest as BI
from src.scholar import book_notes as BN
from src.scholar.quote_verify import PageIndex

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_SKILLS = REPO_ROOT / "docs" / "skills"
AGENTS_SKILLS = REPO_ROOT / ".agents" / "skills"

SCHOLAR_SKILLS = (
    "ask-notes",
    "manuscript-selfcheck",
    "paper-audit",
    "read-book",
    "read-paper",
    "scholar-notes",
    "scholar-search",
    "scholar-write",
    "screen-journal",
)
TRANSLATE_SKILLS = ("translate-book", "translate-paper")


def _run_help(*args: str) -> str:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, *args, "--help"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"{args} --help failed: {proc.stderr}"
    return proc.stdout + "\n" + proc.stderr


def test_skill_docs_and_symlinks_resolve():
    for name in SCHOLAR_SKILLS:
        skill_dir = DOCS_SKILLS / name
        skill_md = skill_dir / "SKILL.md"
        assert skill_md.is_file(), f"Missing {skill_md}"
        text = skill_md.read_text(encoding="utf-8")
        assert text.startswith("---\n"), f"Missing YAML frontmatter in {skill_md}"
        assert f"name: {name}" in text, f"Frontmatter name mismatch in {skill_md}"
        assert "description:" in text, f"Missing description in {skill_md}"

        link = AGENTS_SKILLS / name
        assert link.is_symlink(), f"Expected symlink at {link}"
        assert link.resolve() == skill_dir.resolve()
        assert (link / "SKILL.md").is_file()

    for name in TRANSLATE_SKILLS:
        skill_dir = DOCS_SKILLS / name
        link = AGENTS_SKILLS / name
        assert link.is_symlink(), f"Expected symlink at {link}"
        assert link.resolve() == skill_dir.resolve()
        assert (link / "SKILL.md").is_file()


def test_skill_referenced_scripts_exist():
    skill_files = sorted(DOCS_SKILLS.glob("*/SKILL.md"))
    assert len(skill_files) >= len(SCHOLAR_SKILLS) + len(TRANSLATE_SKILLS)

    referenced: set[str] = set()
    for path in skill_files:
        text = path.read_text(encoding="utf-8")
        for script_name in re.findall(r"scripts/([A-Za-z0-9_.-]+\.py)", text):
            referenced.add(script_name)
            target = REPO_ROOT / "scripts" / script_name
            assert target.is_file(), f"{path} references missing scripts/{script_name}"
        for shell_name in re.findall(r"scripts/([A-Za-z0-9_.-]+\.sh)", text):
            target = REPO_ROOT / "scripts" / shell_name
            assert target.is_file(), f"{path} references missing scripts/{shell_name}"

    assert referenced, "Expected at least one scripts/*.py reference in docs/skills/*/SKILL.md"


@pytest.mark.parametrize(
    ("args", "expected_tokens"),
    [
        (
            ("scripts/manage_profile.py",),
            ("list", "show", "use", "create", "validate", "diff"),
        ),
        (
            ("scripts/manage_profile.py", "create"),
            ("--standalone", "--from", "--description", "--force"),
        ),
        (
            ("scripts/frontier_radar.py",),
            (
                "--list",
                "--group",
                "--all-groups",
                "--days",
                "--baseline-days",
                "--source",
                "--exclude-commentary",
                "--summarize",
                "--profile",
                "--json",
                "--out",
            ),
        ),
        (
            ("scripts/search_pubs.py",),
            (
                "--source",
                "europepmc",
                "preprints",
                "openalex",
                "s2",
                "multi",
                "--sort",
                "--min-citations",
                "--oa-only",
                "--dedup",
                "--snowball",
                "--direction",
                "--profile",
                "--expand-profile",
                "--abstract",
                "--json",
            ),
        ),
        (
            ("scripts/screen_journal.py",),
            (
                "--from",
                "--to",
                "--stage",
                "--no-llm",
                "--no-prefilter",
                "--exclude-non-research",
                "--profile",
            ),
        ),
        (
            ("scripts/book_digest.py",),
            ("manifest", "questions", "triage", "read", "import-legacy", "verify", "finalize", "status"),
        ),
        (
            ("scripts/book_digest.py", "verify"),
            ("--slug", "--slack", "--min-rate", "--show"),
        ),
        (
            ("scripts/manage_library.py",),
            ("stats", "health", "list", "status", "tag", "project", "note", "export-bib"),
        ),
        (
            ("scripts/manage_library.py", "list"),
            ("--status", "--tag", "--project", "--include-retracted", "--json"),
        ),
        (
            ("scripts/manage_library.py", "status"),
            ("--set", "active", "muted", "archived"),
        ),
        (
            ("scripts/manage_library.py", "tag"),
            ("--add", "--remove"),
        ),
        (
            ("scripts/manage_library.py", "export-bib"),
            ("--tag", "--project", "--status", "--include-retracted", "--out"),
        ),
        (
            ("scripts/notes_search.py",),
            (
                "--batch-queries",
                "--batch",
                "--role",
                "--tier",
                "--month",
                "--series",
                "--full-text-only",
                "--mode",
                "--level",
                "--min-score",
                "--rerank",
                "--no-rerank",
                "--rerank-pool",
                "--limit",
                "--cite",
                "--book",
                "--year-from",
                "--year-to",
                "--venue",
                "--tag",
                "--project",
                "--status",
                "--include-muted",
                "--include-archived",
                "--json",
                "--paper-lanes",
            ),
        ),
        (
            ("scripts/build_topics.py",),
            (
                "--profile",
                "--topics-config",
                "--topic",
                "--affected-by",
                "--affected-by-note",
                "--verify",
                "--audit",
                "--dry-run",
                "--list",
            ),
        ),
        (
            ("scripts/rag_bench.py",),
            (
                "--cases",
                "--suite",
                "--mode",
                "--level",
                "--type",
                "--limit",
                "--paper-lanes",
                "--rerank",
                "--rerank-pool",
                "--batch",
                "--json",
            ),
        ),
    ],
)
def test_documented_cli_flags_exist_in_help(args: tuple[str, ...], expected_tokens: tuple[str, ...]):
    help_text = _run_help(*args)
    for token in expected_tokens:
        assert token in help_text, f"{token!r} missing from {' '.join(args)} --help"


def test_skill_docs_and_agents_contracts_present():
    def _read(rel: str) -> str:
        return (REPO_ROOT / rel).read_text(encoding="utf-8")

    s_search = _read("docs/skills/scholar-search/SKILL.md")
    for needle in ("europepmc", "preprints", "openalex", "s2", "multi", "--snowball", "--expand-profile", "frontier_radar.py", "⛔ 已撤稿"):
        assert needle in s_search

    s_screen = _read("docs/skills/screen-journal/SKILL.md")
    for needle in ("config/venue_lists.yaml", "--profile", "--no-prefilter", "--exclude-non-research", "search_results_<slug>.json", "frontier_radar.py"):
        assert needle in s_screen

    s_notes = _read("docs/skills/scholar-notes/SKILL.md")
    for needle in ("manage_library.py", "manage_profile.py", "export-bib", "RETRACTED", "--year-from", "--rerank-pool", "CJK 2-gram", "citekey", "--add", "--set"):
        assert needle in s_notes

    s_write = _read("docs/skills/scholar-write/SKILL.md")
    for needle in ("export-bib", "RETRACTED", "⛔ 已撤稿", "--rerank-pool", "book_digest.py verify", "build_topics.py --audit"):
        assert needle in s_write

    s_ask = _read("docs/skills/ask-notes/SKILL.md")
    for needle in ("--profile", "_grounding_result", "QAAudit.bare_cites", "build_topics.py --verify", "--audit"):
        assert needle in s_ask

    s_paper = _read("docs/skills/read-paper/SKILL.md")
    for needle in ("--profile", "manage_library.py", "verify_citable_numbers", "quote_verify", "--add", "--set"):
        assert needle in s_paper

    s_book = _read("docs/skills/read-book/SKILL.md")
    for needle in ("book_digest.py verify", "quote_verify", "selected=True", "退出码 `1`"):
        assert needle in s_book

    s_audit = _read("docs/skills/paper-audit/SKILL.md")
    for needle in ("search_pubs.py --snowball", "manage_library.py health"):
        assert needle in s_audit

    s_self = _read("docs/skills/manuscript-selfcheck/SKILL.md")
    for needle in ("--status all", "manage_library.py health", "book_digest.py verify"):
        assert needle in s_self

    agents_md = _read("docs/agents/scholar_notes_AGENTS.md")
    for needle in ("scripts/manage_profile.py", "scripts/manage_library.py", "scripts/frontier_radar.py", "scripts/rag_bench.py", "--suite", "--batch", "--rerank-pool"):
        assert needle in agents_md


def _setup_book(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, ch1_quotes: list[str], ch2_quotes: list[str]):
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "test.pdf").write_bytes(b"%PDF")      # cmd_verify 先确认 PDF 在场；页文本由下方打桩
    man = BI.BookManifest(
        slug="TestBook",
        pdf_path=str(tmp_path / "test.pdf"),
        entry_type="book",
        title="Test Book",
        authors=["A. Author"],
        year=2025,
        citekey="author2025test",
        n_pages=2,
        page_offset=0,
        chapters=[
            {"number": 1, "title": "1 Intro", "level": 2, "pdf_start": 1, "pdf_end": 1, "label": "1", "subsections": []},
            {"number": 2, "title": "2 Methods", "level": 2, "pdf_start": 2, "pdf_end": 2, "label": "2", "subsections": []},
        ],
    )
    bdir = BN.book_dir(notes_dir, man.slug)
    bdir.mkdir(parents=True, exist_ok=True)
    man.save(bdir)

    for num, quotes in ((1, ch1_quotes), (2, ch2_quotes)):
        ch = man.chapter(num)
        cr = {
            "from_full_text": True,
            "source": "manual-book",
            "sections": [
                {
                    "heading": "研究问题",
                    "sentences": [{"text": q, "tag": "可引用证据", "page": str(num)} for q in quotes],
                }
            ],
        }
        BN.write_chapter_bundle(
            BN.chapter_bundle_path(notes_dir, man.slug, num),
            manifest=man,
            chapter=ch,
            status="final",
            close_reading_final=cr,
            cross_check_report={"verified_count": len(quotes) or 1},
        )

    pages = [
        "Chapter one discusses identifiable missingness mechanisms in longitudinal cohorts.",
        "Chapter two explains sensitivity analysis bounds under informative dropout.",
    ]
    idx = PageIndex(pages, offset=0)

    monkeypatch.setattr(
        book_digest,
        "load_scholar_settings",
        lambda *_a, **_kw: SimpleNamespace(processing=SimpleNamespace(notes_dir=notes_dir)),
    )
    monkeypatch.setattr(BI, "page_index_for", lambda _man: idx)
    return notes_dir, man


def test_book_digest_cmd_verify_passes_when_above_min_rate(tmp_path, monkeypatch):
    q1 = '作者引用原文："identifiable missingness mechanisms in longitudinal cohorts"。'
    q2 = '作者引用原文："sensitivity analysis bounds under informative dropout"。'
    notes_dir, man = _setup_book(tmp_path, monkeypatch, ch1_quotes=[q1], ch2_quotes=[q2])

    args = SimpleNamespace(config="unused", slug=man.slug, slack=1, min_rate=0.8, show=5)
    rc = book_digest.cmd_verify(args)
    assert rc == 0
    assert BN.quotecheck_path(notes_dir, man.slug, 1).exists()
    assert BN.quotecheck_path(notes_dir, man.slug, 2).exists()


def test_book_digest_cmd_verify_fails_on_overall_or_single_chapter_below_min_rate(tmp_path, monkeypatch):
    valid_q1 = '作者引用原文："identifiable missingness mechanisms in longitudinal cohorts"。'
    valid_q2 = '作者引用原文："sensitivity analysis bounds under informative dropout"。'
    bad_q = '作者误引原文："completely fabricated sentence not present anywhere in book"。'

    # Case A: overall >= 0.8 (5/6 = 83.3%), but ch2 is 1/2 = 50% < 0.8 -> must fail with exit code 1.
    _setup_book(
        tmp_path / "case_a",
        monkeypatch,
        ch1_quotes=[valid_q1] * 4,
        ch2_quotes=[valid_q2, bad_q],
    )
    args = SimpleNamespace(config="unused", slug="TestBook", slack=1, min_rate=0.8, show=5)
    assert book_digest.cmd_verify(args) == 1

    # Case B: overall < 0.8 -> must fail with exit code 1.
    _setup_book(
        tmp_path / "case_b",
        monkeypatch,
        ch1_quotes=[valid_q1, bad_q],
        ch2_quotes=[bad_q],
    )
    assert book_digest.cmd_verify(args) == 1

    # Case C: zero verbatim quotes across chapters -> tot == 0 -> returns 0.
    _setup_book(
        tmp_path / "case_c",
        monkeypatch,
        ch1_quotes=["全中文总结句子，不含逐字英文引文。"],
        ch2_quotes=["第二章纯中文归纳句子，不含逐字英文引文。"],
    )
    assert book_digest.cmd_verify(args) == 0
