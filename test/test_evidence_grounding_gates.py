# -*- coding: utf-8 -*-
"""生成侧数字/引用接地的回归：精读与回填的 token 级数字回查、deep_research 引用定稿、
手动精读草稿与终稿回查、--profile 入口、概念页/问答总述接地、书籍引文现场回验、
周报增量摘要接地。"""
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from src.scholar import closereading as cr_mod                       # noqa: E402
from src.scholar import pdf_ingest as pi                             # noqa: E402
from src.scholar import qa as Q                                      # noqa: E402
from src.scholar import topic_weekly as W                            # noqa: E402
from src.scholar import topics as T                                  # noqa: E402
from src.scholar.book_ingest import BookManifest                     # noqa: E402
from src.scholar.book_notes import (                                 # noqa: E402
    chapter_bundle_path, segments_from_book, write_chapter_bundle,
)
from src.scholar.deep_research import DeepResearchClient, finalize_citations  # noqa: E402
from src.scholar.quote_verify import PageIndex                       # noqa: E402
from src.scholar.schema import (                                     # noqa: E402
    CloseReading, CloseReadSection, CloseReadSentence, PaperMetadata, PaperSegment,
    ScholarSettings,
)


def _load_script(name):
    spec = importlib.util.spec_from_file_location(
        "wsb_" + name, REPO / "scripts" / "{}.py".format(name))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BF = _load_script("backfill_methods")
RP = _load_script("read_pdf")
AN = _load_script("ask_notes")
BD = _load_script("book_digest")


def _cr(*texts, tag="可引用证据"):
    return CloseReading(sections=[CloseReadSection(
        heading="关键结论", sentences=[CloseReadSentence(text=t, tag=tag) for t in texts])])


# ---------------- token 级数字回查 ----------------

@pytest.mark.parametrize("claim,body,kept", [
    ("AUC 0.85。", "AUC 为 0.853。", False),          # 不再被更长的数字子串接住
    ("共 48 个中心。", "始于 1948 年的队列。", False),
    ("召回 48.8%。", "recall = 0.488", True),          # 百分比换算是同一事实
    ("样本 1,234 例。", "共 1234 例患者", True),
    ("lr 3e-4。", "lr 3, batch 4", False),             # 科学计数法整体回查
    ("lr 3e-4。", "learning rate 3e-4", True),
    ("lr 1e-3。", "learning rate 0.001", True),
    ("效应 -3e-4。", "effect 3e-4", False),             # 负号失真拦截
    ("效应 -3e-4。", "effect -0.0003", True),           # 负科学计数法等价保留
    ("范围 1-3e-4。", "values 1 and 3e-4", True),       # 区间横杠不误判为负号
])
def test_verify_citable_numbers_token_level(claim, body, kept):
    out = _cr(claim)
    demoted = cr_mod.verify_citable_numbers(out, body)
    assert (out.sections[0].sentences[0].tag == "可引用证据") is kept
    assert demoted == (0 if kept else 1)


def test_backfill_fact_check_uses_token_matching():
    sents = [{"text": "【评估协议】AUC 0.85(p.8)。", "tag": "可引用证据"},
             {"text": "【队列与划分】训练集 52,695 例(p.8)。", "tag": "可引用证据"}]
    bad, demoted = BF.fact_check(sents, "[p.8]\nAUC 0.853，训练集 52,695 例。")
    assert bad == "" and demoted == 1
    assert sents[0]["tag"] is None and sents[1]["tag"] == "可引用证据"


def test_backfill_save_ledger_is_atomic(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(BF, "_atomic_write", lambda p, c: calls.append((p, c)))
    BF.save_ledger(tmp_path, {"version": 1, "papers": {"x": {}}})
    assert len(calls) == 1 and json.loads(calls[0][1])["papers"] == {"x": {}}


# ---------------- deep_research 引用定稿 ----------------

def _paper(i, title, **meta):
    return PaperSegment(segment_id=i, paper_id="p{}".format(i), priority_score=1.0,
                        metadata=PaperMetadata(paper_id="p{}".format(i), title=title,
                                               source_email_id="e", **meta))


PAPERS = [_paper(1, "Alpha", doi="10.1/a"), _paper(2, "Beta"), _paper(3, "Gamma")]


def test_finalize_citations_strips_model_refs_and_flags_out_of_range():
    content = ("# 绪论\n\n甲[1]。乙[2, 7]。丙[0]。丁[1-2]。\n\n"
               "## References\n\n[1] Made Up 2020. DOI: 10.9/fake\n[9] Ghost\n")
    out, stats = finalize_citations(content, PAPERS)
    assert "Made Up" not in out and "Ghost" not in out and "10.9/fake" not in out
    assert "乙[2]⚠️[越界引用:7]" in out and "丙⚠️[越界引用:0]" in out
    assert "丁[1-2]" in out
    assert stats["out_of_range"] == 2 and stats["stripped_model_references"] == 1
    refs = out.split("## 参考文献", 1)[1]
    assert "[1]" in refs and "Alpha" in refs and "DOI: 10.1/a" in refs
    assert "Beta" in refs and "Gamma" not in refs          # 只列被有效引用的编号
    assert stats["n_cited"] == 2


def test_finalize_citations_without_valid_cites_lists_all_inputs():
    out, stats = finalize_citations("没有任何引用的正文。\n\n## 参考文献\n\n[1] 编的", PAPERS)
    refs = out.split("## 参考文献", 1)[1]
    assert "编的" not in out
    assert "正文未出现有效编号引用" in refs
    assert refs.index("Alpha") < refs.index("Beta") < refs.index("Gamma")
    assert stats["n_cited"] == 0


def test_thesis_introduction_postprocesses_before_save(tmp_path):
    env = tmp_path / "s.env"
    env.write_text("GMAIL__CREDENTIALS_PATH=c\nGMAIL__TOKEN_PATH=t\nLLM__PROVIDER=gemini\n"
                   "LLM__GEMINI_API_KEY=K\nLLM__MODEL=m\n", encoding="utf-8")
    settings = ScholarSettings.from_env_file(env)
    settings.processing.output_dir = tmp_path / "out"
    client = DeepResearchClient(settings)
    fake = SimpleNamespace(call=lambda *a, **k: "正文[1][5]。\n\n## 参考文献\n\n[5] 伪造",
                           current_provider="fake")
    client._llm_client = fake
    res = client.generate_thesis_introduction(PAPERS, research_topic="t")
    md = Path(res["output_file"]).read_text(encoding="utf-8")
    assert "⚠️[越界引用:5]" in md and "伪造" not in md and "Alpha" in md
    meta = json.loads(Path(res["output_file"].replace(".md", "_meta.json")).read_text("utf-8"))
    assert meta["citation_check"]["out_of_range"] == 1


def test_prompts_restrict_citations_to_input_list():
    tpl = (REPO / "config/prompts/thesis_introduction_prompt.md").read_text(encoding="utf-8")
    assert "经典文献" not in tpl and "里程碑" not in tpl and "DOI: 10." not in tpl
    assert "[1]..[{{PAPER_COUNT}}]" in tpl
    client = DeepResearchClient.__new__(DeepResearchClient)
    client.settings = SimpleNamespace(processing=SimpleNamespace(research_interests="ri"))
    p = client._build_thesis_prompt(PAPERS, "t", 1000)
    assert "[1]..[3]" in p and "seminal" not in p and "Include DOI" not in p
    r = client._build_review_prompt(PAPERS, "area", "narrative")
    assert "[1]..[3]" in r and "(Author, Year)" not in r


# ---------------- 手动精读草稿/终稿回查 + --profile ----------------

def test_ingest_pdf_verifies_draft_numbers(tmp_path, monkeypatch):
    txt = "AUROC 为 0.82，共 120 例。 " * 50
    monkeypatch.setattr(pi, "extract_pdf_text_with_stats", lambda p, **k: (txt, len(txt)))
    monkeypatch.setattr(pi, "pdf_page_count", lambda p: 3)
    monkeypatch.setattr(pi, "extract_pdf_ids",
                        lambda p, t="": {"doi": None, "arxiv_id": None, "title": "T"})
    meta = PaperMetadata(paper_id="pm", title="T", authors=["A"], doi="10.5/m")
    monkeypatch.setattr(pi, "resolve_metadata", lambda ids, **k: (meta, "crossref-doi"))
    monkeypatch.setattr(pi, "extract_abstract", lambda t, llm: ("en", "zh"))
    monkeypatch.setattr(pi, "deep_read_chunks", lambda *a, **k: [{"_chunk": 1, "claims": ["c"]}])
    monkeypatch.setattr(pi, "synthesize_deep_read", lambda *a, **k: (
        _cr("AUROC 为 0.82。", "AUROC 为 0.99。"), "一句话", False))
    r = pi.ingest_pdf(Path("/x.pdf"), tmp_path, "2026-07", llm=None)
    script = pi.load_bundle(Path(r["bundle"]))["close_reading_script"]
    tags = [s["tag"] for s in script["sections"][0]["sentences"]]
    assert tags == ["可引用证据", None]


def test_read_pdf_final_numbers_checked_against_pdf(tmp_path, monkeypatch, capsys):
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF")
    monkeypatch.setattr(pi, "extract_pdf_text", lambda p, **k: "AUROC 0.82 on 120 patients")
    seg = SimpleNamespace(close_reading=_cr("AUROC 0.82。", "AUROC 0.91。"))
    n = RP._verify_final_numbers(seg, {"pdf_path": str(pdf)}, "b.paper.json")
    assert n == 1
    out = capsys.readouterr().out
    assert "AUROC 0.91" in out and "AUROC 0.82。" not in out


def test_read_pdf_final_check_skips_missing_pdf(capsys):
    seg = SimpleNamespace(close_reading=_cr("AUROC 0.91。"))
    assert RP._verify_final_numbers(seg, {"pdf_path": "/nope/x.pdf"}, "b.paper.json") == 0
    assert seg.close_reading.sections[0].sentences[0].tag == "可引用证据"
    assert "跳过终稿数字回查" in capsys.readouterr().out


def test_read_pdf_ingest_profile_applied_before_settings(monkeypatch):
    seen = []
    monkeypatch.setattr("src.scholar.research_profile.apply_profile_arg",
                        lambda name: seen.append(("profile", name)))

    def _boom(cfg):
        seen.append(("settings", cfg))
        raise SystemExit(0)
    monkeypatch.setattr(RP, "_load_settings", _boom)
    with pytest.raises(SystemExit):
        RP.cmd_ingest(SimpleNamespace(config="c", profile="clinical"))
    assert seen == [("profile", "clinical"), ("settings", "c")]


def test_ask_notes_unknown_profile_exits_2(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["ask_notes.py", "--profile", "no-such-profile-x", "--list"])
    assert AN.main() == 2
    assert "no-such-profile-x" in capsys.readouterr().err


# ---------------- 概念页分歧说明/总述、问答 answer 接地 ----------------

def _ev(ref, citekey, text):
    return T.Evidence(ref=ref, citekey=citekey, text=text, role="citable", section="s",
                      note_file="n.md", note_line=1, score=0.9)


EVS = [_ev("E1", "a2024X", "AUROC 为 0.82。"), _ev("E2", "b2024Y", "AUROC 为 0.75。"),
       _ev("E3", "c2024Z", "无数字。")]


def test_topics_checks_dispute_note_and_summary():
    data = {
        "summary": "总体 AUROC 在 0.75 到 0.93 之间。",
        "sections": [{"heading": "h", "claims": [{"text": "AUROC 0.82", "evidence": ["E1"]}]}],
        "disputes": [{"issue": "性能", "position_a": "0.82", "evidence_a": ["E1"],
                      "position_b": "0.75", "evidence_b": ["E2"],
                      "note": "差距约 0.07，另有 0.66 的报告。"}],
    }
    _, rep = T.validate_synthesis(data, EVS)
    where = {d["where"]: d["numbers"] for d in rep.ungrounded_details}
    assert where.get("总述") == ["0.93"]
    assert "0.66" in where.get("分歧说明", [])


def test_qa_checks_answer_numbers():
    data = {"answer": "多数研究 AUROC 约 0.82，个别达 0.97。",
            "points": [{"text": "AUROC 0.82", "evidence": ["E1"]}], "gaps": []}
    qa, rep = Q.validate_qa(data, EVS)
    assert qa["answer_ungrounded"] == ["0.97"]
    assert any(d["where"] == "总述" for d in rep.ungrounded_details)


def test_qa_answer_without_used_refs_is_not_checked():
    qa, rep = Q.validate_qa({"answer": "约 0.97。", "points": [], "gaps": []}, EVS)
    assert qa["answer_ungrounded"] == [] and rep.ungrounded_numbers == 0


# ---------------- 书籍引文现场回验 + PDF 失效提示 ----------------

QUOTE = '原文写道 "missing data mechanisms are central to valid inference here"。'


def _manifest(pdf_path):
    return BookManifest(
        slug="B", pdf_path=str(pdf_path), entry_type="book", title="Book", year=2019,
        citekey="b2019", n_pages=40, page_offset=0,
        chapters=[{"number": 1, "title": "1 Intro", "level": 2, "pdf_start": 1, "pdf_end": 2,
                   "label": "1", "subsections": []}])


def _write_ch(notes_dir, man):
    final = {"sections": [{"heading": "h", "sentences": [
        {"text": QUOTE, "tag": "可引用证据", "page": "1"}]}]}
    write_chapter_bundle(chapter_bundle_path(notes_dir, man.slug, 1), manifest=man,
                         chapter=man.chapter(1), status="final", close_reading_final=final,
                         cross_check_report={"verified_count": 2},
                         quote_verify={"total": 1, "passed": 1, "pass_rate": 1.0})


def test_book_gate_reverifies_quotes_when_pdf_present(tmp_path, monkeypatch):
    pdf = tmp_path / "b.pdf"
    pdf.write_bytes(b"%PDF")
    man = _manifest(pdf)
    _write_ch(tmp_path, man)
    built = []

    def _idx(m):
        built.append(m.slug)
        return PageIndex(["completely different page text " * 5, "other page"])
    monkeypatch.setattr("src.scholar.book_ingest.page_index_for", _idx)
    segs, skipped, broken, _ = segments_from_book(tmp_path, man)
    assert built == ["B"]
    assert not segs and skipped and "ch01" in skipped[0]      # 缓存 1.0 不再作数


def test_book_gate_falls_back_to_cached_report_without_pdf(tmp_path):
    man = _manifest(tmp_path / "gone.pdf")
    _write_ch(tmp_path, man)
    segs, skipped, broken, _ = segments_from_book(tmp_path, man)
    assert len(segs) == 1 and not skipped


def test_book_digest_hints_fix_command_when_pdf_missing(tmp_path, monkeypatch, capsys):
    man = _manifest(tmp_path / "gone.pdf")
    hint = BD._pdf_missing_hint(man)
    assert "book_digest.py manifest --slug B --type book <新PDF路径>" in hint
    monkeypatch.setattr(BD, "load_scholar_settings", lambda c: None)
    monkeypatch.setattr(BD, "_load", lambda s, slug: (man, tmp_path))
    monkeypatch.setattr(BD, "_notes_dir", lambda s: tmp_path)
    assert BD.cmd_verify(SimpleNamespace(config="c", slug="B")) == 1
    assert "<新PDF路径>" in capsys.readouterr().out
    real = tmp_path / "b.pdf"
    real.write_bytes(b"%PDF")
    assert BD._pdf_missing_hint(_manifest(real)) == ""


# ---------------- 周报增量摘要接地 ----------------

def test_weekly_synthesis_flags_ungrounded_numbers():
    changes = [{"slug": "p1", "before": "AUROC 0.80。", "after": "AUROC 0.85。",
                "new_citekeys": ["k1", "k2"]},
               {"slug": "p2", "before": "", "after": "缺失率 30%。", "new_citekeys": []}]
    syn = {"overview": ["2 个页面更新，AUROC 升到 0.85。", "缺失率达 45%。"],
           "pages": {"p1": ["AUROC 由 0.80 升至 0.85。", "新增 2 篇论文。", "提升到 0.9。"],
                     "p2": ["缺失率 30%。"]}}
    out = W.flag_ungrounded_numbers(syn, changes)
    flag = "⚠️ 含页面正文中未出现的数字"
    assert [flag in b for b in out["pages"]["p1"]] == [False, False, True]
    assert flag not in out["pages"]["p2"][0]
    assert [flag in b for b in out["overview"]] == [False, True]


def test_weekly_synthesis_does_not_globally_exempt_zero_or_metric_counts():
    changes = [
        {"slug": "p1", "before": "", "after": "AUROC 0.81。", "new_citekeys": []},
        {"slug": "p2", "before": "", "after": "F1 0.72。", "new_citekeys": ["k1"]},
        {"slug": "p3", "before": "", "after": "准确率 0.88。", "new_citekeys": ["k2", "k3", "k4", "k5"]},
    ]
    syn = {
        "overview": ["本周更新 3 页、新增 5 篇论文。", "AUC=3。"],
        "pages": {"p1": ["偏差为 0。"], "p2": [], "p3": []},
    }
    out = W.flag_ungrounded_numbers(syn, changes)
    flag = "⚠️ 含页面正文中未出现的数字"
    assert flag not in out["overview"][0]
    assert flag in out["overview"][1]
    assert flag in out["pages"]["p1"][0]
