# -*- coding: utf-8 -*-
"""Regression tests for Phase 1 bugfixes across scholar and translator modules."""
from __future__ import annotations

import asyncio
import http.client
import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from src.scholar import book_triage as BT
from src.scholar import closereading as CR
from src.scholar import gmail_client as GC
from src.scholar import grounding as GR
from src.scholar import profile_drift as PD
from src.scholar import qa as QA
from src.scholar import quote_verify as QV
from src.scholar import synthesis_common as SC
from src.scholar import topics as TP
from src.scholar import zotero_sync as ZS
from src.scholar.book_ingest import BookManifest, Chapter
from src.scholar.schema import (
    CloseReadSection,
    CloseReadSentence,
    CloseReading,
    PaperMetadata,
    PaperSegment,
)
from src.translator.engine_gemini_async import AsyncGeminiTranslator
from src.translator.engine_openai import OpenAICompatibleTranslator


# 1. grounding.py -----------------------------------------------------------

def test_grounding_unary_negative_and_percent_matching():
    assert "-0.35" in GR.pool_numbers("效应量为 -0.35，基线 0.12")
    assert GR.pool_numbers("COVID-19 队列") == set()

    chk_ok = GR.check_numbers("回归系数为 -0.35。", "β = -0.35")
    assert chk_ok.ok is True
    assert chk_ok.grounded == 1

    chk_neg = GR.check_numbers("回归系数为 -0.35。", "β = 0.35")
    assert chk_neg.ok is False
    assert chk_neg.ungrounded == ["-0.35"]

    assert GR.numbers_match("−0.35", "-0.35") is True
    assert GR.numbers_match("0.5%", "0.005") is True
    assert GR.numbers_match("0.5%", "0.5%") is True
    assert GR.numbers_match("0.5%", "50") is False
    assert GR.numbers_match("50", "0.5%") is False
    assert GR.numbers_match("48.8%", "0.488") is True
    assert GR.numbers_match("48.8 %", "0.488") is True
    assert GR.numbers_match("48.8%", "48.8") is True
    assert GR.numbers_match("0.5%", "0.5") is False


# 2. synthesis_common.py ----------------------------------------------------

def test_inline_ref_re_ignores_e2e_and_icd10_matches_refs():
    assert SC._INLINE_REF_RE.findall("E2E training and ICD-10 E11.9 cohort") == []
    assert SC._INLINE_REF_RE.findall("See [E1] and E2, 据E3所示") == ["1", "2", "3"]

    ev_map = {
        "E1": SC.Evidence("E1", "alpha2024", "text1", "citable", None, None, None, 0.9),
        "E2": SC.Evidence("E2", "beta2025", "text2", "method", None, None, None, 0.8),
    }
    rep = SC.ValidationReport()
    out = SC.backtranslate_inline_refs(
        "An E2E model for E11.9 uses [E1] and E2.", ev_map, rep
    )
    assert "E2E" in out
    assert "E11.9" in out
    assert "[@alpha2024]" in out
    assert "[@beta2025]" in out
    assert rep.invalid_refs == 0


# 3. quote_verify.py --------------------------------------------------------

def test_quote_verify_find_anywhere_cross_page_and_extract_verbatim():
    pages = [
        "Observational cohorts often have\n1 Running Header",
        "2 Running Header\nlimited quality across multicenter ICU records.",
        "This uses a repeated-\nsampling procedure across cohorts.",
    ]
    idx = QV.PageIndex(pages, offset=0)
    assert idx.find_anywhere("often have limited quality across multicenter ICU records") == 1

    # Dehyphenated cross-page match (hyphen dropped or spaced on page 1, continued on page 2)
    pages_hy = [
        "This design uses repeatedsampling\n1 Header",
        "2 Header\nacross heterogeneous clinical sites.",
    ]
    idx_hy = QV.PageIndex(pages_hy, offset=0)
    assert idx_hy.find_anywhere("repeated-sampling across heterogeneous clinical sites") == 1

    long_ascii = "this exact clause exceeds thirty two characters easily"
    long_curly = "“this curly quote is long enough in character count”"
    short_ascii = "too short quote"
    text = f'作者指出 "{long_ascii}"，并且 "{short_ascii}"，另外 {long_curly}。'
    extracted = QV.extract_verbatim(text)
    assert extracted == [long_ascii]


# 4. topics.py --------------------------------------------------------------

def test_topics_validate_synthesis_isolated_dispute_refs_and_residual_refs(tmp_path):
    ev1 = TP.Evidence("E1", "smith2024", "AUC was 0.88 on site A.", "citable", None, None, None, 0.9)
    ev2 = TP.Evidence("E2", "jones2025", "AUC was 0.61 on site B.", "refutable", None, None, None, 0.85)
    ev3 = TP.Evidence("E3", "lee2025", "Cohort characteristics described.", "method", None, None, None, 0.8)

    data = {
        "summary": "Summary [E1].",
        "sections": [],
        "disputes": [
            {
                "issue": "Performance gap",
                # Side A cites 0.61 without citing E2; E2 only appears in Side B.
                # Separate mine_a/mine_b ensures Side B's inline E2 cannot ground Side A's 0.61.
                "position_a": "Method A achieved 0.61",
                "evidence_a": ["E1"],
                "position_b": "Method B reported E2 with 0.61",
                "evidence_b": ["E3"],
                "note": "",
            }
        ],
        "gaps": [],
    }
    cleaned, rep = TP.validate_synthesis(data, [ev1, ev2, ev3])
    assert len(cleaned["disputes"]) == 1
    assert rep.ungrounded_numbers == 1
    assert rep.ungrounded_details[0]["where"] == "分歧·一方"
    assert rep.ungrounded_details[0]["numbers"] == ["0.61"]

    # PageAudit.residual_refs
    topics_dir = tmp_path / "topics"
    topics_dir.mkdir()
    page = topics_dir / "mnar.md"
    page.write_text(
        "---\n"
        "topic: mnar\n"
        "generated_at: '2026-10-01T00:00:00'\n"
        "---\n"
        "<!-- BEGIN GENERATED v1 h=abc · 由 test 生成 -->\n"
        "E2E pipeline for E11.9 still leaks E7 in prose [@smith2024].\n"
        "  > - [@smith2024] Original quote with E99 inside\n"
        "## 本页证据\n"
        "- ● **E1** `[@smith2024]`\n"
        "  > AUC was 0.88 on site A.\n"
        f"{TP.GEN_END}\n"
        "\n## 我的批注\n\nE12 note from human.\n",
        encoding="utf-8",
    )
    index = {
        "generated_at": "2026-10-01T00:00:00",
        "papers": [
            {
                "citekey": "smith2024",
                "duplicate_of": None,
                "highlights": [{"text": "AUC was 0.88 on site A."}],
            }
        ],
    }
    audits = TP.audit_topic_pages(topics_dir, index)
    assert len(audits) == 1
    assert audits[0].residual_refs == ["E7"]
    assert audits[0].ok is False


# 5. qa.py ------------------------------------------------------------------

def test_qa_run_audit_strict_recomputes_counters_and_bare_cites(tmp_path):
    ev1 = SC.Evidence("E1", "smith2024", "Observed AUC was 0.85.", "citable", None, None, None, 0.9)
    ev2 = SC.Evidence("E2", "jones2025", "Enrolled n = 100 ICU patients.", "citable", None, None, None, 0.88)

    qa = {
        "answer": "Summary [@smith2024].",
        "points": [
            {
                "text": "Unfaithful claim with wrong number 9.99",
                "refs": ["E1"],
                "quote_refs": ["E1"],
                "theory": True,
            },
            {
                "text": "Faithful claim with 100 patients",
                "refs": ["E2"],
                "quote_refs": ["E2"],
                "theory": True,
            },
        ],
        "caveats": [],
        "gaps": [],
        "inline_refs": ["E1", "E2"],
        "prose_inline_refs": [],
    }
    report = QA.QAValidationReport(
        kept_claims=2,
        used_refs=2,
        numbers_checked=2,
        ungrounded_numbers=1,
        ungrounded_claims=1,
        ungrounded_details=[{"where": "论断", "numbers": ["9.99"], "text": qa["points"][0]["text"]}],
    )

    class FakeLLM:
        def call(self, prompt, **kwargs):
            return (
                '{"audits": ['
                '{"id": "P1", "verdict": "不忠实", "reason": "数字与原文不符"},'
                '{"id": "P2", "verdict": "忠实", "reason": "与原文一致"}'
                "]}"
            )

    template = "Question: {{QUESTION}}\n{{CLAIMS_BLOCK}}"
    info = QA.run_audit(
        FakeLLM(), qa, [ev1, ev2], template, question="Test Q", mode="theory", strict=True, report=report
    )
    assert info["status"] == "ok"
    assert len(info["dropped"]) == 1
    assert len(qa["points"]) == 1
    assert qa["points"][0]["text"] == "Faithful claim with 100 patients"
    assert report.audit_dropped == 1
    assert report.kept_claims == 1
    assert report.used_refs == 1
    assert report.numbers_checked == 1
    assert report.ungrounded_numbers == 0
    assert report.ungrounded_claims == 0
    assert report.ungrounded_details == []

    # QAAudit.bare_cites
    qa_dir = tmp_path / "qa"
    qa_dir.mkdir()
    question = "How does MNAR behave?"
    slug = QA.qa_slug(question)
    (qa_dir / f"{slug}.md").write_text(
        "---\n"
        f"qa: {slug}\n"
        f'question: "{question}"\n'
        "---\n"
        "<!-- BEGIN GENERATED v4 h=abc · 由 test 生成 -->\n"
        "Valid [@smith2024] and leaked @rogue2024 bare mention.\n"
        f"{QA.GEN_END}\n"
        "\n## 我的批注\n\n@colleague check this note.\n",
        encoding="utf-8",
    )
    index = {"papers": [{"citekey": "smith2024", "duplicate_of": None, "highlights": []}]}
    audits = QA.audit_qa_pages(qa_dir, index)
    assert len(audits) == 1
    assert audits[0].bare_cites == ["@rogue2024"]
    assert audits[0].ok is False


# 6. book_triage.py ---------------------------------------------------------

def test_book_triage_non_dict_json_sets_error_and_selected():
    ch = Chapter(number=3, title="Missing Data Theory", level=1, pdf_start=1, pdf_end=2, label="3")
    manifest = BookManifest(
        slug="rubin2020",
        pdf_path="rubin2020.pdf",
        entry_type="book",
        title="Test Book",
        authors=["R. Little"],
        citekey="rubin2020",
    )
    pages = ["Page 1 body text.", "Page 2 summary text."]
    specs = [SimpleNamespace(slug="mnar", title="MNAR", question="What is MNAR?")]

    class ListLLM:
        def call(self, prompt, **kwargs):
            return "[1, 2, 3]"

    res = BT.triage_chapter(ch, manifest, pages, specs, ListLLM(), interests="MNAR")
    assert res.error
    assert res.selected is True


# 7. closereading.py --------------------------------------------------------

def test_closereading_read_tail_appendix_merges_chunk_models_and_fell_back(monkeypatch):
    cr = CloseReading(
        sections=[CloseReadSection(heading="研究问题", sentences=[CloseReadSentence(text="Main", tag=None)])],
        n_chunks=1,
        chunk_models=["model-a"],
        fell_back=False,
    )
    seg = PaperSegment(
        segment_id=1,
        paper_id="p1",
        metadata=PaperMetadata(paper_id="p1", title="Test Paper"),
    )
    cr2 = CloseReading(
        sections=[CloseReadSection(heading="讨论", sentences=[CloseReadSentence(text="Tail", tag="可引用证据")])],
        n_chunks=2,
        chunk_models=["model-a", "model-b"],
        served_model="model-c",
        fell_back=True,
        synth_truncated=True,
        synth_dropped_chunks=1,
    )

    monkeypatch.setattr(CR, "deep_close_read", lambda *args, **kwargs: cr2)
    tail_text = "Appendix empirical details. " * 120
    used_body = CR.read_tail_appendix(
        cr, seg, tail_text, "MNAR", llm=object(), model="model-a", max_chars=5000, max_chunks=2, source="arxiv"
    )
    assert len(used_body) >= 2000
    assert cr.chunk_models == ["model-a", "model-b", "model-c"]
    assert cr.fell_back is True
    assert cr.n_chunks == 3
    assert cr.sections[-1].heading == "附录·讨论"


# 8. profile_drift.py -------------------------------------------------------

def test_profile_drift_dynamic_lookback_and_mixed_timezones():
    now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
    labels = [
        {
            "title": "Paper 1",
            "filter_decision": "EXCLUDE",
            "user_decision": "keep",
            "exclude_reason": "X1",
            "confirmed_at": "2026-10-10T08:00:00+00:00",
        },
        {
            "title": "Paper 2",
            "filter_decision": "EXCLUDE",
            "user_decision": "keep",
            "exclude_reason": "X1",
            "confirmed_at": "2026-10-12T08:00:00",
        },
        {
            "title": "Paper 3",
            "filter_decision": "EXCLUDE",
            "user_decision": "keep",
            "exclude_reason": "X1",
            "confirmed_at": "2026-10-15T08:00:00+08:00",
        },
    ]
    analysis = PD.analyze(labels, now=now, lookback_weeks=12, min_cluster=3, min_share=0.5)
    assert analysis.lookback_weeks == 12
    assert analysis.n_labels == 3
    assert len(analysis.clusters) == 1
    report = PD.render_report(analysis, profile={})
    assert "近 12 周" in report


# 9. gmail_client.py --------------------------------------------------------

def test_gmail_client_tz_aware_date_header_normalized_to_naive():
    client = GC.GmailClient.__new__(GC.GmailClient)
    client.settings = SimpleNamespace(processing=SimpleNamespace(scholar_sender=None))
    msg = {
        "id": "msg-1",
        "threadId": "thr-1",
        "labelIds": ["INBOX"],
        "payload": {
            "headers": [
                {"name": "Date", "value": "Mon, 10 Aug 2026 12:30:00 +0000"},
                {"name": "From", "value": "scholar-alerts-noreply@google.com"},
                {"name": "Subject", "value": "Scholar Alert - MNAR"},
            ]
        },
    }
    meta = client.parse_email_metadata(msg)
    assert isinstance(meta.received_at, datetime)
    assert meta.received_at.tzinfo is None


# 10. zotero_sync.py --------------------------------------------------------

def test_zotero_sync_no_trailing_sleep_after_final_attempt(monkeypatch):
    client = ZS.ZoteroConnectorClient()
    monkeypatch.setattr(client, "_bbt_search_pick", lambda term, nd, title: None)
    sleeps = []
    monkeypatch.setattr(ZS.time, "sleep", lambda sec: sleeps.append(sec))

    assert client.resolve_citekey(doi="10.1000/test", retries=3, delay=0.5) is None
    assert sleeps == [0.5, 0.5]

    sleeps.clear()
    assert client.resolve_citekey(doi="10.1000/test", retries=1, delay=0.5) is None
    assert sleeps == []


# 11. engine_openai.py ------------------------------------------------------

def test_openai_http_post_json_preserves_query_string(monkeypatch):
    recorded = []

    class FakeResp:
        status = 200
        reason = "OK"

        def read(self):
            return b'{"ok": true}'

    class FakeConn:
        def __init__(self, host, timeout=None):
            self.host = host
            self.timeout = timeout
            self.sock = None

        def request(self, method, path, body=None, headers=None):
            recorded.append((method, path, body, headers))

        def getresponse(self):
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", FakeConn)
    tr = OpenAICompatibleTranslator.__new__(OpenAICompatibleTranslator)
    out = tr._http_post_json(
        "https://api.example.com/openai/deployments/gpt/chat/completions?api-version=2024-06-01",
        b"{}",
        {"Content-Type": "application/json"},
        15,
    )
    assert out == '{"ok": true}'
    assert recorded[0][0] == "POST"
    assert recorded[0][1] == "/openai/deployments/gpt/chat/completions?api-version=2024-06-01"


# 12. engine_gemini_async.py ------------------------------------------------

def test_gemini_async_empty_candidates_or_parts_raises_value_error():
    async def _run_with(resp):
        base = SimpleNamespace(
            settings=SimpleNamespace(
                processing=SimpleNamespace(
                    max_retries=1,
                    max_context_length=1000,
                    async_max_workers=1,
                    vision_max_concurrent=1,
                    async_batch_timeout=10,
                )
            ),
            generation_config={},
            cache_refs={},
            _formal_phase=False,
            prompt_manager=SimpleNamespace(
                format_glossary=lambda g: "",
                format_text_prompt=lambda **kw: "prompt",
            ),
            _generate_content=lambda **kw: resp,
        )
        tr = AsyncGeminiTranslator(base)
        try:
            segs = [SimpleNamespace(segment_id=1, original_text="Hello world")]
            return await tr.translate_text_batch_async(segs, context="")
        finally:
            tr.cleanup()

    res_empty_cands = asyncio.run(_run_with(SimpleNamespace(candidates=[])))
    assert res_empty_cands == ["[Failed: Empty Gemini response candidates/parts]"]

    res_empty_parts = asyncio.run(
        _run_with(SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[]))]))
    )
    assert res_empty_parts == ["[Failed: Empty Gemini response candidates/parts]"]


# 13. docs/skills/translate-paper/scripts/build_main.py ---------------------

def test_translate_paper_build_main_notice_escaping_and_prepend():
    script_path = Path(__file__).resolve().parents[1] / "docs" / "skills" / "translate-paper" / "scripts" / "build_main.py"
    spec = importlib.util.spec_from_file_location("translate_paper_build_main", script_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)

    escaped = mod.notice_text({
        "authors": ["O'Connor_Lab", "Smith"],
        "title": "100% Improvement & Loss_v2",
        "license": "CC_BY 4.0 & 100%",
    })
    assert r"O'Connor\_Lab 等人" in escaped
    assert r"100\% Improvement \& Loss\_v2" in escaped
    assert r"CC\_BY 4.0 \& 100\%" in escaped

    minimal = mod.notice_text({})
    assert "原作者" in minimal
    assert "原论文" in minimal
    assert "译文仅用于个人学习与研究。" in minimal

    body, where = mod.insert_notice("Section 1 content", "NOTE")
    assert where == "prepend"
    assert body.endswith("Section 1 content")
    assert "NOTE" in body
