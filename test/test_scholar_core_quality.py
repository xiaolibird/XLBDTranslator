"""Scholar 的并发回退、来源记录、批次恢复与跨入口一致性。"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import numpy as np
import pytest

from src.scholar import academic_search, cli, closereading, fulltext, llm_client, notes
from src.scholar import pdf_ingest, qa, synthesis_store, topics, workflow, zotero_sync
from src.scholar.paper_extractor import ScholarEmailParser
from src.scholar.schema import CloseReading, DigestOutput, DigestStatus, LLMSettings, ScholarSettings


def test_synthesis_store_compares_source_times_at_microsecond_precision(tmp_path, monkeypatch):
    page = tmp_path / "topics" / "topic.md"
    page.parent.mkdir()
    page.write_text("---\ntopic: topic\n---\n正文", encoding="utf-8")
    stamp = 1_730_000_000_000_000_300
    os.utime(page, ns=(stamp, stamp))
    embed = Mock(model="test")
    embed.embed.return_value = np.ones((1, 2))
    synthesis_store.sync_synthesis_store(tmp_path, embed)
    db = tmp_path / synthesis_store.SYNTHESIS_DB_NAME
    warning = Mock()
    monkeypatch.setattr(synthesis_store.logger, "warning", warning)
    assert synthesis_store.SynthesisStore.load(db) is not None
    warning.assert_not_called()
    os.utime(page, ns=(stamp, stamp + 2000))
    synthesis_store.SynthesisStore.load(db)
    assert "更新的页面" in warning.call_args.args[0]


def test_content_refusal_keeps_primary_available_during_fallback(monkeypatch):
    client = llm_client.LLMClient(LLMSettings(provider="deepseek", fallback_providers="ollama:local"))
    waiting, release = Event(), Event()
    temporary = httpx.Client()

    def create(name):
        return {"model": "main", "client": temporary if name == "ollama" else None}

    def respond(conn, prompt, *args):
        if prompt == "A":
            if conn["name"] == "deepseek":
                raise RuntimeError("Output blocked")
            waiting.set()
            assert release.wait(5)
        return conn["model"]

    monkeypatch.setattr(client, "_create", create)
    monkeypatch.setattr(client, "_call_once", respond)
    primary = client.conn
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(client.call_with_meta, "A")
        try:
            assert waiting.wait(5)
            text, meta = pool.submit(client.call_with_meta, "B").result(timeout=5)
            assert (text, meta.provider, meta.fell_back) == ("main", "deepseek", False)
            assert client.conn is primary and client._chain_idx == 0
            assert not temporary.is_closed
        finally:
            release.set()
        text, meta = a.result(timeout=5)
    assert (text, meta.chain_index, meta.fell_back) == ("local", 1, True)
    assert temporary.is_closed and client.conn is primary


def test_temporary_provider_failure_closes_connection_without_advancing_primary(monkeypatch):
    client = llm_client.LLMClient(LLMSettings(fallback_providers="claude-agent,ollama"))
    temporary = httpx.Client()
    monkeypatch.setattr(client, "_create", Mock(side_effect=[
        {"model": "main"}, ValueError("missing CLI"), {"model": "local", "client": temporary}]))
    monkeypatch.setattr(client, "_call_once", Mock(side_effect=[
        RuntimeError("content policy"), RuntimeError("HTTP 402")]))
    with pytest.raises(RuntimeError, match="402"):
        client.call("A")
    assert temporary.is_closed and client.current_provider == "deepseek"


def test_temporary_fallback_closes_generic_client_and_preserves_degraded_streak(monkeypatch):
    client = llm_client.LLMClient(LLMSettings(provider="deepseek", fallback_providers="gemini"))
    client._degraded_streak = 2
    closed = []

    class FakeGenaiClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                return SimpleNamespace(text="fallback ok", model_version="gemini-test")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(client, "_create", lambda name: (
        {"provider": "openai", "model": "main", "client": None} if name == "deepseek"
        else {"provider": "gemini", "model": "gemini-test", "client": FakeGenaiClient()}
    ))
    monkeypatch.setattr(client, "_call_once", llm_client.LLMClient._call_once.__get__(client))

    class RefusalResponse:
        status_code = 200

        @staticmethod
        def raise_for_status():
            pass

        @staticmethod
        def json():
            return {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]}

    primary_client = Mock()
    primary_client.post.return_value = RefusalResponse()
    client._conn = {
        "provider": "openai",
        "name": "deepseek",
        "model": "main",
        "base_url": "https://example.invalid",
        "api_key": "k",
        "client": primary_client,
        "chain_idx": 0,
    }
    monkeypatch.setattr(client, "_is_content_refusal", lambda e: "content_filter" in str(e))

    text, meta = client.call_with_meta("A")
    assert text == "fallback ok" and meta.fell_back is True and meta.provider == "gemini"
    assert closed == [True]
    assert client._degraded_streak == 2


@pytest.mark.parametrize("bmc", [False, True])
def test_candidates_keep_suppression_counts_for_current_paper(monkeypatch, bmc):
    budget = fulltext.RouteBudget(skipped_routes=7)
    meta = academic_search.item_to_segment(
        {"title": "Paper", "doi": "10.1186/sample" if bmc else "10.1000/sample"}, 1).metadata

    def candidates(*args, **kwargs):
        budget.skipped_routes += 2
        budget.exhausted = True
        return [("openalex", "https://example.org/article.pdf")]

    monkeypatch.setattr(fulltext, "polite_get", Mock(side_effect=RuntimeError("HTTP 503")))
    monkeypatch.setattr(fulltext.HOST_BREAKER, "is_blocked", lambda host: bmc)
    monkeypatch.setattr(fulltext, "extra_route_candidates", candidates)
    result = fulltext.resolve_oa_pdf(meta, email="me@example.org", client=Mock(),
                                     extra_routes=True, budget=budget)
    assert result.extra["routes_suppressed"] == 4 + int(bmc)
    assert result.extra["routes"] == (["openalex", "springer-bmc"] if bmc else ["openalex"])
    assert len(result.candidates) == len(result.extra["routes"])


@pytest.fixture
def digest(tmp_path, monkeypatch):
    settings = ScholarSettings(_env_file=None)
    proc = settings.processing
    proc.output_dir = tmp_path / "digest"
    proc.notes_dir = tmp_path / "notes"
    proc.batch_size = 2
    proc.translate_abstracts = True
    proc.closeread_enabled = True
    proc.closeread_top_n = 2
    wf = workflow.ScholarWorkflow(settings)
    wf.segments = [academic_search.item_to_segment({"title": f"Paper {i}"}, i) for i in range(3)]
    monkeypatch.setattr(workflow, "notify", Mock())
    return wf


@pytest.mark.parametrize("recover", [True, False])
def test_digest_retries_only_unfinished_papers_after_rewind(digest, monkeypatch, recover):
    calls = []
    first, second, third = digest.segments

    def process(batch):
        calls.append([s.segment_id for s in batch])
        if batch == [first, second]:
            first.status = DigestStatus.COMPLETED
            raise RuntimeError("first failure")
        if batch == [second] and not recover:
            raise RuntimeError("retry failure")
        for seg in batch:
            seg.status = DigestStatus.COMPLETED

    def rewind():
        assert second.status == DigestStatus.FAILED and second.error_message == "first failure"
        calls.append("rewind")

    monkeypatch.setattr(digest, "_process_batch", process)
    monkeypatch.setattr(digest.llm_client, "rewind_chain", rewind)
    digest._step_process_papers()
    assert calls == [[0, 1], [2], "rewind", [1]]
    assert first.is_processed and third.is_processed
    if recover:
        assert second.is_processed and second.error_message is None
        workflow.notify.assert_not_called()
    else:
        assert second.status == DigestStatus.FAILED and second.error_message == "retry failure"
        assert "1/3" in workflow.notify.call_args.args[1]


def test_digest_rejects_all_failed_batches_after_retry(digest, monkeypatch):
    process = Mock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(digest, "_process_batch", process)
    with pytest.raises(RuntimeError, match="2/2"):
        digest._step_process_papers()
    assert process.call_count == 4
    assert all(s.status == DigestStatus.FAILED for s in digest.segments)
    workflow.notify.assert_called_once()


def test_digest_zotero_import_failure_reaches_caller(digest, monkeypatch):
    monkeypatch.setitem(sys.modules, "src.scholar.zotero_sync", None)
    with pytest.raises(ImportError):
        digest._step_sync_zotero()


@pytest.fixture
def notes_output(monkeypatch):
    monkeypatch.setattr(zotero_sync, "sync_segments_to_zotero", Mock(return_value={}))
    monkeypatch.setattr(notes, "auto_shot_kwargs", Mock(return_value={}))
    write = Mock(return_value={})
    monkeypatch.setattr(notes, "write_notes", write)
    return write


@pytest.mark.parametrize("top_n,pending,done", [(2, 1, 0), (0, 2, 0), (2, 0, 0), (2, 2, 1)])
def test_digest_close_read_gate_counts_pending_only(digest, notes_output, monkeypatch, top_n, pending, done):
    digest.settings.processing.closeread_top_n = top_n
    for seg in digest.segments[pending:]:
        seg.close_reading = CloseReading()
    read = Mock(return_value=done)
    monkeypatch.setattr(closereading, "close_read_segments", read)
    if top_n and pending and not done:
        with pytest.raises(RuntimeError, match="全文精读 0/1"):
            digest._step_sync_zotero()
        notes_output.assert_not_called()
    else:
        digest._step_sync_zotero()
        notes_output.assert_called_once()
    assert read.call_args.args[0] == digest.segments[:pending]


@pytest.mark.parametrize("fail", [False, True])
def test_zotero_sync_releases_llm_client(digest, notes_output, tmp_path, monkeypatch, fail):
    path = tmp_path / "input.json"
    DigestOutput(digest_id="test", segments=digest.segments).save_to_file(path)
    args = SimpleNamespace(input=path, base_url=None, notes_dir=None, no_pdf=True,
                           no_enrich=True, collection=None, translation_server=None, notes_only=True)
    factory = Mock()
    monkeypatch.setattr(llm_client, "LLMClient", factory)
    read = Mock(side_effect=RuntimeError("offline") if fail else None, return_value=1)
    monkeypatch.setattr(closereading, "close_read_segments", read)
    if fail:
        with pytest.raises(RuntimeError, match="offline"):
            cli.run_zotero_sync(args, digest.settings)
    else:
        cli.run_zotero_sync(args, digest.settings)
    assert read.call_args.args[2] is factory.return_value
    factory.return_value.close.assert_called_once_with()


def test_qa_page_uses_own_schema_and_shared_merge_rules():
    fm = "---\nqa: sample\n---"
    zone = topics.DEFAULT_USER_ZONE + "批注"
    page = qa.qa_assemble(fm, "原文", zone)
    assert page == topics.assemble(fm, "原文", zone, generator=qa.QA_GENERATOR,
                                   schema_version=qa.QA_SCHEMA_VERSION)
    merged, status = qa.merge_qa_page(fm, "正文", page)
    assert status == "merged" and "批注" in merged
    assert f"BEGIN GENERATED v{qa.QA_SCHEMA_VERSION} " in merged
    assert qa.merge_qa_page(fm, "正文", page.replace("原文", "手改")) == (None, "conflict")
    refs = {"E1": SimpleNamespace(citekey="book", pages="12"),
            "E2": SimpleNamespace(citekey="paper")}
    assert qa._cite_str(["E1", "E2", "E1"], refs) == "[@book, p. 12] [@paper]"


def test_paper_id_matches_across_search_email_and_pdf():
    item = {"title": " A Paper ", "authors": [" Ann ", "BOB", "Cal", "Dee"]}
    expected = academic_search.generate_paper_id("a paper", ["ann", "bob", "cal"])
    assert academic_search._generate_paper_id is academic_search.generate_paper_id
    assert academic_search.item_to_segment(item, 1).paper_id == expected
    assert pdf_ingest._meta_from_crossref(item).paper_id == expected
    assert ScholarEmailParser().generate_paper_id(**item) == expected
