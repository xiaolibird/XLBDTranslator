"""札记回填、命令行预览与共享写入接口。"""
import json
import subprocess
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from scripts import audit_citekeys_vs_pmlr as citekeys
from scripts import audit_venue_quality, backfill_abstracts, backfill_article_numbers
from scripts import backfill_deepread as deepread
from scripts import backfill_methods as methods
from scripts import backfill_pmlr_metadata as pmlr
from scripts import backfill_provenance, book_digest, calibrate_evidence_sufficiency
from scripts import export_timeline_xlsx, filter_eval
from src.scholar import book_ingest, book_notes, closereading, embed_store, llm_client
from src.scholar import metadata_writeback, notes_index, paths


def test_abstract_keys_follow_metadata_priority():
    entry = dict(citekey="chen2025", title="Sample Paper", dedup_key="doi:10.1/x",
                 arxiv_id="2501.12345", url="https://proceedings.mlr.press/v287/chen25a.html")
    keys = ["doi:10.1/x", "arxiv:2501.12345", "pmlr:v287/chen25a", "title:samplepaper"]
    abstracts = {key: "Text\n" + key for key in keys}
    for key in keys:
        seg = deepread.segment_from_entry(entry, 1, abstracts)
        chunks = embed_store.chunks_from_index({"papers": [entry]}, abstracts)
        assert seg.original_abstract == "Text " + key
        assert next(c.text for c in chunks if c.level == "abstract").endswith(seg.original_abstract)
        del abstracts[key]
    assert embed_store.lookup_abstract_for_entry(entry, abstracts) == ""


@pytest.mark.parametrize("expand,accept,expected", [
    (True, True, "Cached abstract"), (True, False, ""), (False, True, ""),
])
def test_deepread_supplies_abstract_only_when_accepted(tmp_path, monkeypatch, capsys,
                                                       expand, accept, expected):
    entry = dict(citekey="chen2025", title="Sample Paper", dedup_key="doi:10.1/x",
                 reading_depth=deepread.TARGET_DEPTH, has_full_text_reading=not expand)
    cache = {"abstracts": {"title:samplepaper": {"abstract": "Cached abstract"}}}
    (tmp_path / embed_store.ABSTRACTS_NAME).write_text(json.dumps(cache), encoding="utf-8")
    if not expected:
        monkeypatch.setattr(embed_store, "load_abstracts", lambda *_: pytest.fail("不应加载摘要"))
        monkeypatch.setattr(embed_store, "lookup_abstract_for_entry", lambda *_: pytest.fail("不应查摘要"))
    monkeypatch.setattr(deepread, "abstract_from_note_md", lambda *_: pytest.fail("不应回读札记"))
    read = Mock(return_value=0)
    monkeypatch.setattr(closereading, "close_read_segments", read)
    monkeypatch.setattr(llm_client, "LLMClient", Mock())
    settings = NS(llm=NS(model="m", closeread_model=""), processing=NS(
        research_interests="", zotero_email="", external_email="", closeread_deep=True,
        closeread_max_chars=1000, closeread_max_chunks=2))
    args = NS(expand=expand, accept_abstract=accept, decision="", tier="", citekey=[],
              redo=True, limit=0, apply=False)
    assert deepread.cmd_run(args, settings, tmp_path, {"papers": [entry]}) == 1
    assert read.call_args.args[0][0].original_abstract == expected
    assert "摘要取自该篇 md" not in capsys.readouterr().out


@pytest.mark.parametrize("image", ["![原文出处 p.1](a.png)", "  ![图1 原文截图](b.png)"])
def test_closeread_warns_only_when_screenshot_refresh_fails(tmp_path, monkeypatch, capsys, image):
    log = Mock()
    monkeypatch.setattr(deepread, "logger", log)
    md = "## 🔴 高 1. Paper [@a2025]\n### 全文精读\n- A\n{}\n- B\n---\n"
    new = ["### 全文精读", "- C"]
    deepread.replace_closeread(md.format(image), "a2025", 1, new)
    log.warning.assert_not_called()

    note = tmp_path / "note.md"
    note.write_text(md.format(image), encoding="utf-8")
    from src.scholar import notes as scholar_notes
    monkeypatch.setattr(scholar_notes, "attach_shots_to_md",
                        Mock(side_effect=RuntimeError("embed offline")))
    settings = NS(llm=NS(model="m"))
    deepread._attach_shots_best_effort(
        tmp_path, settings, {"done": {}}, {"note.md": {"a2025"}}, cache={"embed": Mock()}
    )
    out = capsys.readouterr().out
    assert "原文截图失败" in out and "attach_shots.py" in out


@pytest.mark.parametrize("result,rc", [("ok", 0), ("no_pdf", 0), ("failed", 1), ("exception", 1)])
def test_methods_closes_each_client_and_reports_failure(tmp_path, monkeypatch, result, rc):
    settings = NS(llm=NS(closeread_model="m"), processing=NS(notes_dir=tmp_path))
    monkeypatch.setattr(methods, "_load_settings", lambda _: settings)
    bundle = dict(status="final", paper_id="p", close_reading_final={"sections": [{"heading": "结果"}]})
    monkeypatch.setattr(methods, "_iter_bundles", lambda *_: [(tmp_path / "p.paper.json", bundle)])
    client = Mock()
    monkeypatch.setattr(methods, "LLMClient", lambda _: client)
    work = Mock(return_value={"status": result})
    if result == "exception":
        work.side_effect = RuntimeError("offline")
    monkeypatch.setattr(methods, "backfill_one", work)
    monkeypatch.setattr(methods, "cmd_verify", lambda _: 0)
    args = NS(config="", backup_dir=tmp_path, month="", paper=[], force=False, retry_failed=False,
              limit=0, workers=1, abort_after=3)
    assert methods.cmd_run(args) == rc
    client.close.assert_called_once_with()
    status = methods.load_ledger(tmp_path)["papers"]["p"]["status"]
    assert status == ("failed" if result == "exception" else result)


@pytest.mark.parametrize("failed", [True, False])
def test_pmlr_exit_code_and_default_directory(tmp_path, monkeypatch, failed):
    monkeypatch.setattr(paths, "REPO_ROOT", tmp_path)
    bundle = tmp_path / "output/scholar_notes/manual/2026-08/ji25a.paper.json"
    bundle.parent.mkdir(parents=True)
    bundle.write_text(json.dumps({"pdf_path": "CHIL2025/ji25a.pdf"}), encoding="utf-8")
    fetch = Mock(return_value=(None, "HTTP 503") if failed else ({"volume": "287"}, None))
    monkeypatch.setattr(pmlr, "fetch_pmlr", fetch)
    monkeypatch.setattr(sys, "argv", ["pmlr", "--month", "2026-08", "--dry-run", "--sleep", "0"])
    assert pmlr.main() == int(failed)
    fetch.assert_called_once()


def test_book_draft_uses_manifest_without_extracting_pages(tmp_path, monkeypatch):
    man = book_ingest.BookManifest("B", str(tmp_path / "book.pdf"), "book", chapters=[
        dict(number=1, title="Introduction", level=1, pdf_start=2, pdf_end=6)])
    man.save(book_notes.book_dir(tmp_path, man.slug))
    monkeypatch.setattr(book_digest, "load_scholar_settings", lambda _: NS(processing=NS(notes_dir=tmp_path)))
    monkeypatch.setattr(book_ingest, "extract_pages", lambda *_: pytest.fail("不应抽取整书"))
    assert book_digest.cmd_read(NS(config="", slug="B", only="1", force=False, apply=True)) == 0
    bundle = book_notes.load_chapter_bundle(book_notes.chapter_bundle_path(tmp_path, "B", 1))
    assert bundle["status"] == "draft" and bundle["chapter"]["pdf_end"] == 6


def test_snapshot_records_only_loaded_bibliographies(tmp_path):
    bib = tmp_path / "custom.bib"
    bib.write_text("@article{abc, title={Title}}", encoding="utf-8")
    texts, loaded = filter_eval._read_bibs(NS(bib_arxiv=bib, bib_ieee=tmp_path / "absent.bib"))
    assert texts == {"arxiv": bib.read_text(encoding="utf-8")}
    snap = filter_eval._snapshot(tmp_path, tmp_path, loaded, {})
    assert snap["bib_arxiv"] == {"path": str(bib), "sha256": filter_eval.FE._sha256_file(bib)}
    assert "bib_ieee" not in snap


def test_venue_help_lists_supported_options(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["venue", "--help"])
    with pytest.raises(SystemExit) as exc:
        audit_venue_quality.main()
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "--offline" in help_text and "--openalex" not in help_text


@pytest.mark.parametrize("flags", [["--dry-run"], ["--apply", "--dry-run"]])
def test_citekey_preview_prints_plan_without_writing(tmp_path, monkeypatch, capsys, flags):
    entry = {"citekey": "li2024Model", "dedup_key": "pmlr:v287/chen25a"}
    monkeypatch.setattr(citekeys, "update_index", lambda _: {"papers": [entry]})
    monkeypatch.setattr(citekeys, "_rename_citekey_in_note", lambda *_: pytest.fail("预览不应改键"))
    monkeypatch.setattr(sys, "argv", ["citekeys", "--notes-dir", str(tmp_path), *flags])
    assert citekeys.main() == 0
    assert "li2024Model → chen2025Model" in capsys.readouterr().out


def test_public_writeback_interfaces():
    for name in ("apply_md", "apply_csl", "apply_bundle", "apply_sidecar", "match_bundle",
                 "match_sidecar", "find_heading", "find_line", "section_end", "write_json",
                 "json_style", "norm", "norm_list", "families", "authors_md"):
        assert name in metadata_writeback.__all__
        assert getattr(metadata_writeback, name) is getattr(metadata_writeback, "_" + name)
    assert notes_index.atomic_write is notes_index._atomic_write
    assert notes_index.SECTION_RE is notes_index._SECTION_RE
    assert notes_index.CLOSEREAD_RE is notes_index._CLOSEREAD_RE
    assert export_timeline_xlsx.meta_path is export_timeline_xlsx._meta_path


def test_backfills_share_atomic_writer_and_preserve_json_format(tmp_path, monkeypatch):
    write = Mock(wraps=notes_index.atomic_write)
    monkeypatch.setattr(notes_index, "atomic_write", write)
    backfill_abstracts._atomic_write(tmp_path / "abstracts.json", {"abstracts": {}})
    backfill_article_numbers._atomic_write(tmp_path / "refs.json", [{"page": "1"}])
    monkeypatch.setattr(backfill_provenance, "build_overlay", lambda *_: ({"records": []}, {}))
    monkeypatch.setattr(backfill_provenance, "_print_report", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["provenance", "--notes-dir", str(tmp_path), "--apply"])
    backfill_provenance.main()
    assert [c.args[0].name for c in write.call_args_list] == [
        "abstracts.json", "refs.json", "overlay.json", "backfill_report.json"]
    assert (tmp_path / "abstracts.json").read_text() == '{\n "abstracts": {}\n}'
    assert (tmp_path / "refs.json").read_text() == '[\n  {\n    "page": "1"\n  }\n]\n'


def test_calibration_default_notes_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run = Mock(return_value=0)
    monkeypatch.setattr(calibrate_evidence_sufficiency, "run_distribution", run)
    monkeypatch.setattr(sys, "argv", ["calibrate", "--mode", "distribution"])
    assert calibrate_evidence_sufficiency.main() == 0
    assert run.call_args.args[0].notes_dir == paths.REPO_ROOT / "output/scholar_notes"


@pytest.mark.parametrize("script,rc", [("merge_final", 2), ("relink_manual_pdfs", 0), ("shot_pdf", 0)])
def test_cli_runs_outside_repository(tmp_path, script, rc):
    path = paths.REPO_ROOT / "scripts" / (script + ".py")
    result = subprocess.run([sys.executable, "-I", str(path), "--help"], cwd=tmp_path,
                            capture_output=True, text=True)
    assert result.returncode == rc, result.stderr
    assert result.stdout
