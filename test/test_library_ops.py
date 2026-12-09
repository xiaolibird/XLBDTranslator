# -*- coding: utf-8 -*-
"""Tests for `src.scholar.library_ops` and `scripts.manage_library`."""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path

import pytest

from scripts import manage_library as CLI
from src.scholar import library_ops as LO


def _write_index(notes_dir: Path, papers):
    notes_dir.mkdir(parents=True, exist_ok=True)
    p = notes_dir / "literature_index.json"
    p.write_text(
        json.dumps({"schema_version": 5, "papers": papers}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return p


def _sample_papers():
    return [
        {
            "citekey": "smith2025Mnar",
            "title": "Handling {MNAR} Data in {EHR} Cohorts",
            "authors": ["Alice Smith", "Bob Jones"],
            "year": 2025,
            "journal": "Biostatistics",
            "doi": "10.1000/biostat.2025.1",
            "abstract": "We study MNAR mechanisms in longitudinal EHR.",
            "duplicate_of": None,
        },
        {
            "citekey": "doe2024Causal",
            "title": "Causal Inference with Missing Covariates",
            "authors": ["Jane Doe"],
            "year": 2024,
            "doi": "",
            "abstract_len": 420,
            "duplicate_of": None,
        },
        {
            "citekey": "lee2023Muted",
            "title": "Archived Methods Note",
            "authors": ["Chris Lee"],
            "year": 2023,
            "journal": "JMLR",
            "doi": "10.1000/jmlr.2023.7",
            "duplicate_of": None,
        },
        {
            "citekey": "wang2022Archived",
            "title": "Old Survey on Imputation",
            "authors": ["Wei Wang"],
            "year": 2022,
            "doi": "10.1000/survey.2022",
            "abstract": "Survey overview.",
            "duplicate_of": None,
        },
        {
            "citekey": "bad2024RetractedFlag",
            "title": "Retracted Study via Flags",
            "authors": ["X. Bad"],
            "year": 2024,
            "journal": "Fake Journal",
            "flags": ["RETRACTED"],
            "duplicate_of": None,
        },
        {
            "citekey": "bad2023RetractedBool",
            "title": "Retracted Study via Bool",
            "year": 2023,
            "retracted": True,
            "duplicate_of": None,
        },
        {
            "citekey": "bad2022RetractedStatus",
            "title": "Retracted Study via Status",
            "year": 2022,
            "status": "RETRACTED",
            "duplicate_of": None,
        },
        {
            "citekey": "smith2025Mnar",
            "title": "Handling MNAR Data in EHR Cohorts (dup)",
            "year": 2025,
            "doi": "10.1000/biostat.2025.1",
            "duplicate_of": "doi:10.1000/biostat.2025.1@2025-01",
        },
        {
            "citekey": "MISSING-KEY-abc123",
            "citekey_source": "missing",
            "title": "Placeholder Entry",
            "duplicate_of": None,
        },
    ]


def test_load_missing_returns_skeleton(tmp_path):
    assert LO.meta_path(tmp_path) == tmp_path / "paper_meta.json"
    meta = LO.load_paper_meta(tmp_path)
    assert meta == {"version": 1, "papers": {}}
    assert not LO.meta_path(tmp_path).exists()


def test_load_corrupt_raises_value_error(tmp_path):
    LO.meta_path(tmp_path).write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        LO.load_paper_meta(tmp_path)


def test_atomic_save_tmp_naming_and_cleanup(tmp_path, monkeypatch):
    seen_tmp = []
    real_replace = os.replace

    def spy_replace(src, dst):
        seen_tmp.append((Path(src).name, Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    out = LO.save_paper_meta(
        tmp_path,
        {
            "version": 1,
            "papers": {
                "smith2025Mnar": {
                    "status": "muted",
                    "tags": ["mnar", "ehr"],
                    "project": "P1",
                    "priority_override": "high",
                    "note": "Check appendix",
                    "updated_at": "2026-10-01T00:00:00+00:00",
                }
            },
        },
    )
    assert out == LO.meta_path(tmp_path)
    assert seen_tmp
    expected_prefix = "paper_meta.json.tmp-{}-{}".format(os.getpid(), threading.get_ident())
    assert seen_tmp[0][0] == expected_prefix
    assert seen_tmp[0][1] == out
    leftovers = list(tmp_path.glob("*.tmp-*"))
    assert leftovers == []


def test_get_paper_meta_defaults_and_isolation():
    meta = {"version": 1, "papers": {}}
    d1 = LO.get_paper_meta(meta, "unknown2025")
    assert d1 == {
        "status": "active",
        "tags": [],
        "project": "",
        "priority_override": "",
        "note": "",
        "updated_at": "",
    }
    d1["tags"].append("mutated")
    d2 = LO.get_paper_meta(meta, "unknown2025")
    assert d2["tags"] == []


def test_mutations_status_tags_project_priority_note(tmp_path):
    LO.set_status(tmp_path, ["k1", "k2"], "muted")
    LO.add_tags(tmp_path, "k1", ["mnar", "ehr", "mnar"])
    LO.set_project(tmp_path, ["k1", "k2"], "Paper4")
    LO.set_priority_override(tmp_path, "k1", "high")
    LO.set_note(tmp_path, "k1", "Strong baseline comparison")

    meta = LO.load_paper_meta(tmp_path)
    k1 = LO.get_paper_meta(meta, "k1")
    assert k1["status"] == "muted"
    assert k1["tags"] == ["mnar", "ehr"]
    assert k1["project"] == "Paper4"
    assert k1["priority_override"] == "high"
    assert k1["note"] == "Strong baseline comparison"
    datetime.fromisoformat(k1["updated_at"])

    LO.bulk_update_status(tmp_path, ["k1"], "archived")
    LO.remove_tags(tmp_path, ["k1", "nonexistent"], ["ehr"])
    meta2 = LO.load_paper_meta(tmp_path)
    k1_after = LO.get_paper_meta(meta2, "k1")
    assert k1_after["status"] == "archived"
    assert k1_after["tags"] == ["mnar"]
    assert k1_after["project"] == "Paper4"
    assert k1_after["note"] == "Strong baseline comparison"
    assert "nonexistent" not in meta2["papers"]


@pytest.mark.parametrize("bad_status", ["RETRACTED", "retracted", "deleted", "", "ACTIVE"])
def test_invalid_status_raises_value_error(tmp_path, bad_status):
    with pytest.raises(ValueError):
        LO.set_status(tmp_path, ["k1"], bad_status)
    with pytest.raises(ValueError):
        LO.bulk_update_status(tmp_path, ["k1"], bad_status)
    with pytest.raises(ValueError):
        LO.save_paper_meta(tmp_path, {"version": 1, "papers": {"k1": {"status": bad_status}}})
    with pytest.raises(ValueError):
        LO.filter_citekeys([], {"version": 1, "papers": {}}, status=bad_status)


def test_strict_decoupling_retracted_never_unsuppressed_and_index_untouched(tmp_path):
    papers = _sample_papers()
    idx_path = _write_index(tmp_path, papers)
    before_bytes = idx_path.read_bytes()

    # Even explicitly setting status="active" on retracted entries must NOT unsuppress them,
    # and muting/archiving active entries must NOT touch literature_index.json.
    LO.set_status(
        tmp_path,
        ["bad2024RetractedFlag", "bad2023RetractedBool", "bad2022RetractedStatus"],
        "active",
    )
    LO.set_status(tmp_path, ["lee2023Muted"], "muted")
    LO.set_status(tmp_path, ["wang2022Archived"], "archived")

    assert idx_path.read_bytes() == before_bytes

    meta = LO.load_paper_meta(tmp_path)
    active_res = LO.filter_citekeys(papers, meta, status="active")
    assert [e["citekey"] for e in active_res] == ["smith2025Mnar", "doe2024Causal"]

    all_res = LO.filter_citekeys(papers, meta, status="all")
    assert [e["citekey"] for e in all_res] == [
        "smith2025Mnar",
        "doe2024Causal",
        "lee2023Muted",
        "wang2022Archived",
    ]

    with_retracted = LO.filter_citekeys(papers, meta, status="all", include_retracted=True)
    keys_with_ret = {e["citekey"] for e in with_retracted}
    assert {
        "bad2024RetractedFlag",
        "bad2023RetractedBool",
        "bad2022RetractedStatus",
    } <= keys_with_ret


def test_filter_citekeys_tags_subset_and_project(tmp_path):
    papers = _sample_papers()
    LO.add_tags(tmp_path, "smith2025Mnar", ["mnar", "ehr", "benchmark"])
    LO.add_tags(tmp_path, "doe2024Causal", ["mnar", "causal"])
    LO.set_project(tmp_path, ["smith2025Mnar", "lee2023Muted"], "projA")
    LO.set_status(tmp_path, "lee2023Muted", "muted")

    meta = LO.load_paper_meta(tmp_path)

    assert [e["citekey"] for e in LO.filter_citekeys(papers, meta, tags=["mnar"])] == [
        "smith2025Mnar",
        "doe2024Causal",
    ]
    assert [e["citekey"] for e in LO.filter_citekeys(papers, meta, tags=["mnar", "ehr"])] == [
        "smith2025Mnar"
    ]
    assert [e["citekey"] for e in LO.filter_citekeys(papers, meta, project="projA")] == [
        "smith2025Mnar"
    ]
    assert [
        e["citekey"] for e in LO.filter_citekeys(papers, meta, status="all", project="projA")
    ] == ["smith2025Mnar", "lee2023Muted"]


def test_audit_library_health_readonly_and_counts(tmp_path):
    papers = _sample_papers()
    _write_index(tmp_path, papers)

    # Read-only before paper_meta.json exists: must NOT create paper_meta.json
    health0 = LO.audit_library_health(tmp_path)
    assert not LO.meta_path(tmp_path).exists()
    assert health0["total_entries"] == 9
    assert health0["keepers"] == 8
    assert health0["duplicates"] == 1
    assert health0["retracted"] == 3
    assert health0["active"] == 5  # 4 real + MISSING-KEY-abc123
    assert health0["muted"] == 0
    assert health0["archived"] == 0

    # Add curation metadata including a stale citekey
    LO.set_status(tmp_path, "lee2023Muted", "muted")
    LO.set_status(tmp_path, "wang2022Archived", "archived")
    LO.set_status(tmp_path, "ghost1999Old", "muted")

    health = LO.audit_library_health(tmp_path)
    assert health == {
        "total_entries": 9,
        "keepers": 8,
        "duplicates": 1,
        "active": 3,   # smith2025Mnar, doe2024Causal, MISSING-KEY-abc123
        "muted": 1,    # lee2023Muted
        "archived": 1, # wang2022Archived
        "retracted": 3,
        "missing_abstract": 2,  # lee2023Muted, MISSING-KEY-abc123
        "missing_doi": 2,       # doe2024Causal, MISSING-KEY-abc123
        "stale_meta_keys": ["ghost1999Old"],
        "retracted_citekeys": [
            "bad2022RetractedStatus",
            "bad2023RetractedBool",
            "bad2024RetractedFlag",
        ],
        "duplicate_citekeys": ["smith2025Mnar"],
    }


def test_audit_library_health_reads_abstracts_sidecar(tmp_path):
    papers = [
        {"citekey": "a2025", "dedup_key": "doi:10.1/a", "doi": "10.1/a", "duplicate_of": None},
        {"citekey": "b2025", "dedup_key": "doi:10.1/b", "doi": "10.1/b", "duplicate_of": None},
    ]
    _write_index(tmp_path, papers)
    (tmp_path / "abstracts.json").write_text(
        json.dumps({"abstracts": {"doi:10.1/a": {"abstract": "Full abstract text."}}}),
        encoding="utf-8",
    )
    health = LO.audit_library_health(tmp_path)
    assert health["missing_abstract"] == 1
    assert health["missing_doi"] == 0


def test_export_filtered_bib_uses_existing_bib_and_synthesizes_missing(tmp_path):
    papers = _sample_papers()
    _write_index(tmp_path, papers)
    LO.add_tags(tmp_path, ["smith2025Mnar", "doe2024Causal", "bad2024RetractedFlag"], ["mnar"])
    LO.set_status(tmp_path, "lee2023Muted", "muted")

    # Provide all_references.bib containing smith2025Mnar (with nested braces) and retracted bad2024RetractedFlag
    (tmp_path / "all_references.bib").write_text(
        "@article{smith2025Mnar,\n"
        "  title = {Handling {MNAR} Data in {EHR} Cohorts},\n"
        "  author = {Smith, Alice and Jones, Bob},\n"
        "  journal = {Biostatistics},\n"
        "  year = {2025},\n"
        "  volume = {26}\n"
        "}\n\n"
        "@article{bad2024RetractedFlag,\n"
        "  title = {Retracted Study via Flags},\n"
        "  year = {2024}\n"
        "}\n",
        encoding="utf-8",
    )

    bib = LO.export_filtered_bib(tmp_path, tags=["mnar"], status="active")
    # smith2025Mnar comes verbatim from all_references.bib (has volume = {26})
    assert "volume = {26}" in bib
    # doe2024Causal is synthesized cleanly as @misc (no journal)
    assert "@misc{doe2024Causal," in bib
    assert "author = {Jane Doe}" in bib
    # retracted paper MUST be excluded even though present in all_references.bib and tagged
    assert "bad2024RetractedFlag" not in bib
    assert "lee2023Muted" not in bib

    # include_retracted=True allows exporting retracted entry
    bib_ret = LO.export_filtered_bib(tmp_path, tags=["mnar"], status="all", include_retracted=True)
    assert "bad2024RetractedFlag" in bib_ret

    # Synthesizes @article when journal is present and entry missing from all_references.bib
    bib_muted = LO.export_filtered_bib(tmp_path, status="muted")
    assert "@article{lee2023Muted," in bib_muted
    assert "journal = {JMLR}" in bib_muted


def test_cli_subcommands_end_to_end(tmp_path, capsys):
    papers = _sample_papers()
    _write_index(tmp_path, papers)
    nd = str(tmp_path)

    # status / tag / project / note
    assert CLI.main(["--notes-dir", nd, "status", "lee2023Muted", "--set", "muted"]) == 0
    assert CLI.main(["--notes-dir", nd, "status", "wang2022Archived", "--set", "archived"]) == 0
    assert CLI.main(["tag", "--notes-dir", nd, "smith2025Mnar", "doe2024Causal", "--add", "mnar", "ehr"]) == 0
    assert CLI.main(["--notes-dir", nd, "tag", "doe2024Causal", "--remove", "ehr"]) == 0
    assert CLI.main(["--notes-dir", nd, "project", "smith2025Mnar", "doe2024Causal", "StudyA"]) == 0
    assert CLI.main(["--notes-dir", nd, "note", "smith2025Mnar", "Key reference for Table 1"]) == 0
    capsys.readouterr()

    # list --json
    assert CLI.main(["--notes-dir", nd, "list", "--status", "active", "--tag", "mnar", "--project", "StudyA", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [r["citekey"] for r in listed] == ["smith2025Mnar", "doe2024Causal"]
    assert listed[0]["note"] == "Key reference for Table 1"
    assert listed[0]["tags"] == ["mnar", "ehr"]
    assert listed[1]["tags"] == ["mnar"]

    # list --status muted
    assert CLI.main(["--notes-dir", nd, "list", "--status", "muted", "--json"]) == 0
    muted_rows = json.loads(capsys.readouterr().out)
    assert [r["citekey"] for r in muted_rows] == ["lee2023Muted"]

    # stats --json
    assert CLI.main(["--notes-dir", nd, "stats", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["active"] == 3
    assert stats["muted"] == 1
    assert stats["archived"] == 1
    assert stats["retracted"] == 3
    assert stats["projects"] == {"StudyA": 2}

    # health --json
    assert CLI.main(["--notes-dir", nd, "health", "--json"]) == 0
    health = json.loads(capsys.readouterr().out)
    assert health["total_entries"] == 9
    assert health["keepers"] == 8
    assert health["duplicates"] == 1
    assert len(health["retracted_citekeys"]) == 3

    # export-bib stdout
    assert CLI.main(["--notes-dir", nd, "export-bib", "--tag", "ehr", "--status", "active"]) == 0
    bib_out = capsys.readouterr().out
    assert "@article{smith2025Mnar," in bib_out
    assert "doe2024Causal" not in bib_out

    # export-bib --out
    out_bib = tmp_path / "exported" / "refs.bib"
    assert CLI.main([
        "--notes-dir", nd, "export-bib", "--project", "StudyA", "--status", "all", "--out", str(out_bib)
    ]) == 0
    capsys.readouterr()
    content = out_bib.read_text(encoding="utf-8")
    assert "smith2025Mnar" in content
    assert "doe2024Causal" in content
    assert "bad2024RetractedFlag" not in content
