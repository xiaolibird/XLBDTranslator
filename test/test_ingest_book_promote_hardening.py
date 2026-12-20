"""札记身份、书籍精读与外部服务的离线回归测试。"""
import json
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, call

import httpx
import pytest

from scripts import backfill_notes, frontier_radar, inventory_missing_ids, promote_title_identity
from scripts.realign_metadata_ts import _ts_issued
from src.scholar import book_notes, notes, translation_server, zotero_sync
from src.scholar.book_ingest import BookManifest, Chapter, _page_text_columnwise
from src.scholar.gmail_client import GmailClient
from src.scholar.schema import PaperMetadata, PaperSegment, ScholarSettings


@pytest.mark.parametrize("arxiv, titles, expected", [
    (None, ["Other", "  STUDY   title "], 1),
    ("2601.12345", ["Other", "Study title"], 1),
    ("2601.12345", ["Other"], 0),
    (None, ["Other"], None),
    (None, ["Study title", "STUDY TITLE"], None),
])
def test_manual_bundle_requires_unique_match(tmp_path, arxiv, titles, expected):
    entry = dict(citekey="key", note_file="note.md", series="manual", month="2026-01",
                 title="Study title", arxiv_id=arxiv)
    (tmp_path / "note.md").write_text("## Study title [@key]")
    (tmp_path / "note.references.json").write_text('[{"id":"key"}]')
    folder = tmp_path / "manual" / entry["month"]
    folder.mkdir(parents=True)
    for i, title in enumerate(titles):
        meta = {"title": title, "arxiv_id": arxiv if i == 0 else None}
        (folder / f"{i}.paper.json").write_text(json.dumps({"segment": {"metadata": meta}}))
    plan = promote_title_identity.pid.plan_layers(tmp_path, entry, "key", "title:studytitle", "doi:10.1/x")
    if expected is None:
        assert plan["bundle"] is None
        assert len(plan["problems"]) == 1 and "bundle" in plan["problems"][0]
    else:
        assert not plan["problems"]
        assert plan["bundle"] == folder / f"{expected}.paper.json"


def test_promotion_leaves_ambiguous_manual_entry_untouched(tmp_path):
    entry = dict(citekey="key", note_file="note.md", series="manual", month="2026-01",
                 title="Study title", authors=["Lee"], year=2026, dedup_key="title:studytitle")
    (tmp_path / "literature_index.json").write_text(json.dumps({"papers": [entry]}))
    (tmp_path / "note.md").write_text("## Study title [@key]")
    (tmp_path / "note.references.json").write_text('[{"id":"key"}]')
    folder = tmp_path / "manual" / entry["month"]
    folder.mkdir(parents=True)
    for name in ("a", "b"):
        (folder / f"{name}.paper.json").write_text('{"segment":{"metadata":{"title":"Study title"}}}')
    record = {"citekey": "key", "best": dict(entry, doi="10.1/target")}
    report = promote_title_identity.run(tmp_path, [record], apply=True, out_dir=tmp_path / "reports",
                                        vector_sync=lambda: pytest.fail("unexpected vector sync"))
    assert report["results"][0]["status"] == "skip_layers"
    assert not (tmp_path / "_archive").exists()
    assert "10.1/target" not in (tmp_path / "note.references.json").read_text()


@pytest.mark.parametrize("rejected", ['{"status":"draft"}', "{"])
def test_monograph_protects_archived_chapters(tmp_path, rejected):
    book = BookManifest(slug="Example", pdf_path="", entry_type="book", title="Study",
                        isbn="9781119482260", citekey="study2026")
    label = book_notes.note_label(book, "2026-01-01")
    for n in (1, 2):
        path = book_notes.chapter_bundle_path(tmp_path, book.slug, n)
        sentence = {"text": f"Evidence {n}", "tag": "可引用证据", "page": str(n)}
        reading = {"sections": [{"heading": "Results", "sentences": [sentence]}]}
        book_notes.write_chapter_bundle(
            path, manifest=book, chapter=Chapter(n, f"Chapter {n}", 1, n, n), status="final",
            close_reading_final=reading, cross_check_report={"verified_count": 1},
            quote_verify={"total": 1, "pass_rate": 1.0})
    book_notes.rebuild_book(tmp_path, book, label)
    archived = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    path.write_text(rejected)
    result = book_notes.rebuild_book(tmp_path, book, label)
    assert result["refused"] and result["removed_chapters"] == [2]
    assert all(p.read_bytes() == data for p, data in archived.items())
    result = book_notes.rebuild_book(tmp_path, book, label, allow_removals=True)
    assert not result.get("refused")
    assert "Ch.2 ·" not in (tmp_path / (book_notes.note_stem(label) + ".md")).read_text()


@pytest.mark.parametrize("formula_x", [45, 55])
def test_single_column_equation_stays_between_paragraphs(formula_x):
    blocks = [(5, 30, 25, 35, "Heading"), (formula_x, 20, 70, 25, "Equation"),
              (5, 10, 97, 15, "Paragraph")]
    page = SimpleNamespace(rect=SimpleNamespace(x0=0, width=100), get_text=lambda mode: blocks)
    assert _page_text_columnwise(page).splitlines() == ["Paragraph", "Equation", "Heading"]


def test_two_column_page_with_spanning_header_keeps_column_order():
    blocks = [
        (5, 5, 95, 12, "Title"),
        (5, 20, 45, 40, "Left column first paragraph with plenty of body text"),
        (55, 20, 95, 40, "Right column first paragraph with plenty of body text"),
        (5, 45, 45, 65, "Left column second paragraph continuing here"),
        (55, 45, 95, 65, "Right column second paragraph continuing here"),
    ]
    page = SimpleNamespace(rect=SimpleNamespace(x0=0, width=100), get_text=lambda mode: blocks)
    lines = _page_text_columnwise(page).splitlines()
    assert lines[0] == "Title"
    assert lines[1].startswith("Left column first")
    assert lines[2].startswith("Left column second")
    assert lines[3].startswith("Right column first")
    assert lines[4].startswith("Right column second")


@pytest.mark.parametrize("batch_error", [False, True])
def test_gmail_recovers_missing_messages_in_order(batch_error):
    settings = ScholarSettings()
    settings.processing.scholar_sender = "custom@example.org"
    client = GmailClient(settings)
    client._service = Mock()
    batch = client.service.new_batch_http_request.return_value
    client.list_messages = Mock(return_value=[{"id": "a"}, {"id": "b"}])
    client.get_message = Mock(return_value={"id": "a"})
    client.parse_email_metadata = Mock(return_value=SimpleNamespace(subject="Paper"))
    client.get_message_body = Mock(return_value="Body")
    client.mark_as_read = Mock(return_value=True)

    def execute():
        callback = batch.add.call_args.kwargs["callback"]
        callback("b", {"id": "b"}, None)
        if batch_error:
            raise RuntimeError("503")
        callback("a", None, RuntimeError("429"))

    batch.execute.side_effect = execute
    assert [m["message"]["id"] for m in client.fetch_scholar_emails()] == ["a", "b"]
    client.get_message.assert_called_once_with("a", format="full")
    assert client.mark_all_scholar_read() == 2
    for request in client.list_messages.call_args_list:
        assert "from:custom@example.org" in request.kwargs["query"]


def _segment(n):
    meta = PaperMetadata(paper_id=str(n), title=f"Study number {n}")
    return PaperSegment(segment_id=n, paper_id=meta.paper_id, metadata=meta)


@pytest.mark.parametrize("new", [False, True])
def test_zotero_only_saves_unmatched_items(new):
    client = Mock()
    client.get_selected_collection.return_value = {}
    client.resolve_citekey.side_effect = ["existing", None, "added"] if new else ["existing"]
    client.save_items.return_value = "unfiled"
    segments = [_segment(1), _segment(2)] if new else [_segment(1)]
    segments[0].metadata.doi = "10.1/known"
    results = zotero_sync.sync_segments_to_zotero(
        segments, client=client, enrich_crossref=False, attach_pdf=False)
    assert results["1"].saved and results["1"].citekey == "existing"
    assert client.resolve_citekey.call_args_list[0] == call(doi="10.1/known", title="Study number 1", retries=1)
    if new:
        assert [item["title"] for item in client.save_items.call_args.args[0]] == ["Study number 2"]
        assert results["2"].citekey == "added" and not results["2"].filed
    else:
        client.save_items.assert_not_called()


def test_backfill_keeps_first_of_two_enriched_doi_matches(tmp_path, monkeypatch):
    settings = ScholarSettings()
    settings.processing.notes_dir = tmp_path
    args = SimpleNamespace(summary=False, batch_size=10, no_close_read=True)
    segments = [_segment(1), _segment(2)]
    workflow = Mock()
    workflow.return_value.execute.return_value.segments = segments
    monkeypatch.setattr(backfill_notes, "ScholarWorkflow", workflow)

    def enrich(batch, *args, **kwargs):
        for seg in batch:
            seg.metadata.doi = "10.1/same"
        return 2, 0, 0

    monkeypatch.setattr(backfill_notes, "enrich_segments", enrich)
    monkeypatch.setattr(backfill_notes, "resolve_citekeys", lambda *args: {})
    monkeypatch.setattr(notes, "auto_shot_kwargs", lambda *args: {})
    write = Mock(return_value={"note_path": tmp_path / "note.md"})
    monkeypatch.setattr(notes, "write_notes", write)
    seen = set()
    result = backfill_notes.run_month(2026, 1, settings, seen, set(), args)
    assert result["fresh"] == 1 and write.call_args.args[0] == [segments[0]]
    assert "doi:10.1/same" in seen


@pytest.mark.parametrize("days, limit", [(4, 14), (2, 10)])
def test_radar_scales_baseline_and_reports_failed_journals(monkeypatch, capsys, days, limit):
    radar = frontier_radar.FR
    fetch = Mock(side_effect=[radar.JournalPaperList(failed_journals=names)
                              for names in (["A"], ["A", "B"])])
    monkeypatch.setattr(radar, "fetch_journal_papers", fetch)
    assert frontier_radar.main(["--days", "3", "--baseline-days", str(days),
                                "--max-per-journal", "10", "--json"]) == 0
    assert [c.kwargs["max_per_journal"] for c in fetch.call_args_list] == [10, limit]
    assert json.loads(capsys.readouterr().out)["failed_journals"] == ["A", "B"]


def test_inventory_limit_preserves_unqueried_records(tmp_path, monkeypatch):
    papers = [dict(citekey=k, title=f"Predicting missing data in clinical studies {k}",
                   dedup_key=f"title:{k}", month="2026-01") for k in ("one", "two")]
    (tmp_path / "literature_index.json").write_text(json.dumps({"papers": papers}))
    previous = [dict(p, category="incomplete", sources_ok=["openalex", "zotero_ts"],
                     sources_failed=["crossref"], hits=[]) for p in papers]
    prev_path = tmp_path / "previous.json"
    prev_path.write_text(json.dumps({"records": previous}))
    query = Mock(return_value=(None, True))
    monkeypatch.setattr(inventory_missing_ids, "query_crossref", query)
    monkeypatch.setattr(sys, "argv", ["inventory", "--notes-dir", str(tmp_path),
                                     "--resume-from", str(prev_path), "--limit", "1", "--delay", "0"])
    assert inventory_missing_ids.main() == 0
    query.assert_called_once()
    report = next((tmp_path / "_inventory").glob("missing_ids_*.json"))
    records = json.loads(report.read_text())["records"]
    assert len(records) == 2 and previous[1] in records
    assert next(r for r in records if r["citekey"] == "one")["category"] == "no_hit"


def test_identifier_timeout_overrides_only_when_supplied():
    timeouts = []

    def handle(request):
        timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json=[{"title": "Example"}])

    with httpx.Client(transport=httpx.MockTransport(handle), timeout=45) as client:
        for kwargs in ({}, {"timeout": 30.0}, {"timeout": 2.5}, {"timeout": None}, {}):
            assert translation_server.resolve_identifier("10.1/example", client=client, **kwargs)
    assert timeouts == [45, 30, 2.5, None, 45]


@pytest.mark.parametrize("raw, value, precision", [
    ("2026-07-03", date(2026, 7, 3), "day"),
    ("2026-01-01", date(2026, 1, 1), "day"),
    ("March 5, 2026", date(2026, 3, 1), "month"),
    ("Jan 2026", date(2026, 1, 1), "month"),
    ("7/2026", date(2026, 7, 1), "month"),
    ("2026", date(2026, 1, 1), "year"),
])
def test_metadata_and_realignment_share_date_precision(raw, value, precision):
    item = {"date": raw}
    meta = PaperMetadata(paper_id="p", title="Example")
    translation_server.apply_item_to_meta(meta, item)
    assert (meta.publication_date, meta.date_precision) == (value, precision)
    assert _ts_issued(item) == {"date": value, "precision": precision}
    assert translation_server._parse_date(raw) == value.replace(day=1)
