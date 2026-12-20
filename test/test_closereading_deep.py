# -*- coding: utf-8 -*-
"""分块深读（PROCESSING__CLOSEREAD_DEEP）的降级路径回归——灰度上线的准入门禁。

深读把一篇论文的 LLM 调用从 1 次放大到 N+1 次，失败面随之变宽；而无人值守链路
（周一 09:30 的 ingest_notes、每月 1 日 21:30 的 backfill）唯一的自动闸门就是
ingest.py 的「精读 0/N 视为故障批、不写终稿」。这四条用例钉住的正是那个闸门的边界：
部分块失败必须照常出稿（a），致命错误必须收敛成一次单跳回落而不是 N 次空转（b/b2），
只有整篇真的读不出来时才允许把整批拦下（c）。

全程假 llm + 内存字符串：不发网络、不读本地缓存 PDF、不写 output/。
"""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.scholar import closereading as cr                       # noqa: E402
from src.scholar import ingest as ING                            # noqa: E402
from src.scholar.pdf_ingest import chunk_text, deep_read_chunks  # noqa: E402
from src.scholar.schema import PaperMetadata, PaperSegment       # noqa: E402


# ---------------- 夹具：假 llm ----------------

_CHUNK_RESP = ('{"method_details":["用可学习掩码嵌入"],"key_numbers":["AUC=0.91, n=1200"],'
               '"claims":["缺失本身有信息"],"limitations":["单中心"]}')
_SYNTH_RESP = ('{"one_line":"深读汇总",'
               '"sections":[{"heading":"研究问题","sentences":[{"text":"问题","tag":null}]},'
               '{"heading":"结果与效应量","sentences":[{"text":"AUC=0.91","tag":"可引用证据"}]},'
               '{"heading":"逐节通读要点","sentences":[{"text":"节要","tag":null}]}]}')
_SINGLE_RESP = ('{"sections":[{"heading":"关键结论","sentences":'
                '[{"text":"单跳结论","tag":"可引用证据"}]}]}')

# 单跳 prompt 的特征串直接取自被测常量的首段字面量（第一个 {} 占位之前），
# 避免手抄一份字符串后 prompt 一改就静默失配、把「回落了单跳」测成假绿。
_SINGLE_PROMPT_HEAD = cr._CLOSEREAD_PROMPT.split("{")[0]


class _DeepLLM:
    """按 prompt 类型分发的假 llm，可指定哪些块抛错、抛哪类错。

    fail_chunks="all" = 每一块都抛；也可传块号集合（块号从 1 起，与 _CHUNK_PROMPT 的
    「第 i/N 块」一致）。fail_kind 决定错误文本，进而决定 is_credit_error 的判定
    ——402/401 是致命类（触发 fatal_evt 短路），其余走「本块失败、整篇继续」。
    """

    def __init__(self, fail_chunks=(), fail_kind="boom", fail_single=False):
        self.fail_chunks = fail_chunks
        self.fail_kind = fail_kind
        self.fail_single = fail_single
        self.calls = []
        self.chunk_calls = []

    def call(self, prompt, model=None, max_tokens=None, temperature=None, json_mode=False):
        self.calls.append(prompt)
        if prompt.startswith("你在逐块通读"):
            idx = int(re.search(r"第 (\d+)/", prompt).group(1))
            self.chunk_calls.append(idx)
            if self.fail_chunks == "all" or idx in self.fail_chunks:
                raise RuntimeError(self.fail_kind)
            return _CHUNK_RESP
        if prompt.startswith("你在把一篇论文"):
            return _SYNTH_RESP
        if self.fail_single:
            raise RuntimeError("单跳也挂了")
        return _SINGLE_RESP

    def close(self):
        pass  # mock：LLMClient.close() 兼容

    @property
    def n_synth_calls(self):
        return sum(1 for p in self.calls if p.startswith("你在把一篇论文"))


def _seg(paper_id="p1", doi="10.1/oa"):
    meta = PaperMetadata(paper_id=paper_id, title="MNAR in EHR", doi=doi)
    seg = PaperSegment(segment_id=1, paper_id=paper_id, metadata=meta,
                       original_abstract="abs", priority_score=1.0)
    return seg


def _pdf_route(monkeypatch, tmp_path, body):
    """把 close_read_segment 的 PDF 分支接到内存正文上（不下载、不解析真 PDF）。"""
    class _OA:
        pdf_url = "http://x/y.pdf"
        source = "unpaywall"

    # 2026-09-05 起 fulltext_extra_routes 默认打开，resolve_oa_pdf 会多收 extra_routes/route_delay/budget
    # 三个关键字——替身必须接得住，否则 TypeError 会被当成「精读失败」让闸门误响
    monkeypatch.setattr(cr, "resolve_oa_pdf",
                        lambda meta, email="", client=None, **kw: _OA())
    monkeypatch.setattr(cr, "download_pdf", lambda url, dest, **kw: tmp_path / "y.pdf")
    monkeypatch.setattr(cr, "_pdf_text_with_stats",
                        lambda path, max_chars=40000, page_max_chars=None: (body, len(body)))


# ---------------- 夹具：把 run_ingest 压到只剩闸门逻辑 ----------------

def _settings(tmp_path):
    from src.scholar.schema import ScholarSettings
    env_file = tmp_path / "scholar_test.env"
    env_file.write_text(
        "GMAIL__CREDENTIALS_PATH=fake/creds.json\n"
        "GMAIL__TOKEN_PATH=fake/token.json\n"
        "LLM__PROVIDER=gemini\n"
        "LLM__GEMINI_API_KEY=FAKE_KEY_FOR_TEST\n"
        "LLM__MODEL=fake-model\n",
        encoding="utf-8",
    )
    s = ScholarSettings.from_env_file(env_file)
    s.processing.notes_dir = tmp_path / "notes"
    s.processing.output_dir = tmp_path / "out"
    s.processing.closeread_deep = True      # 本文件测的就是开关打开后的那条链路
    return s


def _mock_ingest_io(monkeypatch, llm):
    """只挡掉 run_ingest 的网络/落盘副作用，**保留真的 close_read_segments**——
    闸门测的是「真精读结果 → 是否 raise」，把精读也 mock 掉就只剩同义反复。
    返回记录 write_notes 调用的列表。"""
    monkeypatch.setattr(ING, "enrich_segments", lambda segs, email, ts, **k: (0, 0, 0))
    monkeypatch.setattr(ING, "resolve_citekeys",
                        lambda segs, base: {s.paper_id: None for s in segs})
    import src.scholar.llm_client as llm_client
    monkeypatch.setattr(llm_client, "LLMClient", lambda cfg: llm)
    import src.scholar.notes as notes
    written = []

    def fake_write(*a, **k):
        written.append(1)
        return {"note_path": "fake.md", "docx_path": None}

    monkeypatch.setattr(notes, "write_notes", fake_write)
    return written


# ---------------- (a) 部分块失败：靠可用块出稿，闸门不响 ----------------

def test_partial_chunk_failure_still_synthesizes_and_passes_ingest_gate(monkeypatch, tmp_path):
    """3 块里挂 1 块：synthesize 用剩下 2 块照样出 CloseReading，done≥1，
    ingest 的 0/N RuntimeError 不得被触发、终稿照写。

    这是最常见的一种深读失败（单块超时/单块 JSON 崩），若它能把整批拦下，
    周度入库会因为一块笔记而整周不出札记。
    """
    body = "正文段落。" * 6000                       # 30000 字符 → 3 块
    assert len(chunk_text(body)) == 3               # 夹具前提
    _pdf_route(monkeypatch, tmp_path, body)
    llm = _DeepLLM(fail_chunks={2}, fail_kind="块 2 超时")
    written = _mock_ingest_io(monkeypatch, llm)

    seg = _seg()
    rep = ING.run_ingest([seg], _settings(tmp_path), "2026-08-03",
                         top_n=1, close_read=True, seen=set())

    assert rep["status"] == "ok" and written == [1]   # 闸门没响、终稿照写
    assert rep["full_text"] == 1
    ocr = seg.close_reading
    assert ocr is not None and ocr.reading_depth == "chunked" and ocr.n_chunks == 3
    assert sorted(llm.chunk_calls) == [1, 2, 3]       # 挂掉的块不影响其余块继续读
    assert llm.n_synth_calls == 1                     # 汇总照跑（usable 非空）
    assert "结果与效应量" in [s.heading for s in ocr.sections]


# ---------------- (b) 单块致命：一次块调用 + 一次单跳回落 ----------------

def test_single_chunk_fatal_falls_back_to_exactly_one_single_call(monkeypatch, tmp_path):
    """**显式只切 1 块**的致命路径：块调用抛 402 → 无 usable → synthesize 返回 None
    → deep_close_read 返回 None → 回落单跳。总调用数必须恰好 2（1 块 + 1 单跳）。

    前提写死为单块是刻意的：deep_read_chunks 用 ThreadPoolExecutor 一次性 submit 全部块、
    fatal_evt 只在 worker 入口检查，块数 N≥2 时前 min(N,4) 个 worker 都已越过检查点各发
    一次调用，实际块调用数是 1..min(N,4) 的竞态值。在多块场景下断言精确次数只会让这条
    门禁用例在 CI 上间歇性变红。占位契约另见 (b2)。
    """
    body = "正文段落。" * 1000                        # 5000 字符
    assert len(body) <= 12000 and len(chunk_text(body)) == 1   # 夹具前提：只有 1 块
    _pdf_route(monkeypatch, tmp_path, body)
    llm = _DeepLLM(fail_chunks="all", fail_kind="402 Payment Required: insufficient balance")

    out = cr.close_read_segment(_seg(), "我的研究主线 MNAR/MA-GCT", llm,
                                scratch_dir=tmp_path, deep=True,
                                max_chars=120000, max_chunks=12)

    assert len(llm.calls) == 2                        # 1 次块调用 + 1 次单跳，无空转
    assert llm.chunk_calls == [1]
    assert llm.n_synth_calls == 0                     # 无 usable 块 → 汇总根本不发
    assert llm.calls[1].startswith(_SINGLE_PROMPT_HEAD)   # 第二次确实是单跳精读 prompt
    assert out is not None and out.reading_depth == "single-call" and out.n_chunks == 1
    assert out.from_full_text is True and out.source == "unpaywall"


# ---------------- (b2) 致命错误后的占位契约（max_workers=1，无竞态） ----------------

def test_deep_read_chunks_fills_placeholders_after_fatal_error_serial():
    """首块 402 → 其余块不再发起调用，但必须逐块补 _api_error 占位。

    max_workers=1 让 fatal_evt 的短路行为完全确定（无并发调度竞态）：
    占位条目的**数量与内容**是下游判定的输入（notes 长度 + n_ok/n_api 计数），
    少一条就会把「额度耗尽」判成别的状态。
    """
    llm = _DeepLLM(fail_chunks="all", fail_kind="402 insufficient balance")
    notes = deep_read_chunks(["c1", "c2", "c3", "c4", "c5"], llm, None, max_workers=1)

    assert len(notes) == 5
    assert notes[0]["_chunk"] == 1 and notes[0]["_error"] is True
    assert notes[0]["_api_error"] is True
    for i, n in enumerate(notes[1:], start=2):
        assert n == {"_chunk": i, "_error": True, "_api_error": True}
    assert len(llm.calls) == 1        # 致命后不再烧任何一次调用


# ---------------- (c) 单跳也失败：done==0，闸门必须响 ----------------

def test_deep_and_single_both_fail_returns_none_and_ingest_raises(monkeypatch, tmp_path):
    """块与单跳全挂 → close_read_segment 返回 None、done==0 → ingest 照旧抛
    RuntimeError 且不写终稿。深读不得削弱这条现有语义（否则降级札记会被 seen 永久固化）。
    """
    body = "正文段落。" * 6000
    _pdf_route(monkeypatch, tmp_path, body)
    llm = _DeepLLM(fail_chunks="all", fail_kind="通路挂了", fail_single=True)

    # 先看单篇：深读与单跳双双失败时必须是 None，而不是半成品
    assert cr.close_read_segment(_seg(), "ri", llm, scratch_dir=tmp_path,
                                 deep=True, max_chars=120000) is None

    llm2 = _DeepLLM(fail_chunks="all", fail_kind="通路挂了", fail_single=True)
    written = _mock_ingest_io(monkeypatch, llm2)
    seg = _seg()
    with pytest.raises(RuntimeError, match="全文精读 0/"):
        ING.run_ingest([seg], _settings(tmp_path), "2026-08-03",
                       top_n=1, close_read=True, seen=set())
    assert not written                 # 终稿一个字都没写
    assert seg.close_reading is None


def test_deep_close_read_executes_real_hierarchical_synthesis(monkeypatch):
    """auto 集成必须跑真实生产分层，不能在替身里手工调用旧 _pack_chunk_notes。"""
    from src.scholar import closereading as crmod
    from src.scholar import pdf_ingest as pi

    big = [{"_chunk": i, "claims": ["c" * 5800]} for i in range(1, 13)]
    monkeypatch.setattr(pi, "chunk_text", lambda *a, **k: ["x" * 1000] * 12)
    monkeypatch.setattr(pi, "deep_read_chunks", lambda *a, **k: big)
    llm = _DeepLLM()

    out = crmod.deep_close_read(_seg(), "body", "ri", llm,
                                source="oa-pdf", from_full_text=True)

    assert out is not None and out.source == "oa-pdf" and out.from_full_text is True
    assert out.n_chunks == 12 and out.reading_depth == "chunked"
    assert out.synth_truncated is False and out.synth_dropped_chunks == 0
    assert out.synthesis_mode == "hierarchical"
    assert out.synthesis_provenance["source_chunks"] == 12
    assert out.synthesis_provenance["llm_calls"] == 3
    synth_prompts = [p for p in llm.calls if p.startswith("你在把一篇论文")]
    assert len(synth_prompts) == 3 and all("_truncated" not in p for p in synth_prompts)
    first_pass_ids = [int(cid) for prompt in synth_prompts[:2]
                      for cid in re.findall(r'"_chunk": (\d+)', prompt)]
    assert first_pass_ids == list(range(1, 13))
    assert '"_source_chunks"' in synth_prompts[2]


def test_auto_hierarchical_group_failure_falls_back_to_single(monkeypatch, tmp_path):
    from src.scholar import pdf_ingest as pi

    class _FailSecondGroup(_DeepLLM):
        def call(self, prompt, **kwargs):
            if prompt.startswith("你在把一篇论文") and self.n_synth_calls == 1:
                self.calls.append(prompt)
                raise TimeoutError("第二组超时")
            return super().call(prompt, **kwargs)

    big = [{"_chunk": i, "claims": ["c" * 5800]} for i in range(1, 13)]
    monkeypatch.setattr(pi, "chunk_text", lambda *a, **k: ["x" * 1000] * 12)
    monkeypatch.setattr(pi, "deep_read_chunks", lambda *a, **k: big)
    _pdf_route(monkeypatch, tmp_path, "正文" * 1000)
    llm = _FailSecondGroup()

    out = cr.close_read_segment(_seg(), "ri", llm, scratch_dir=tmp_path,
                                deep=True, max_chars=120000)

    assert out is not None and out.reading_depth == "single-call"
    assert llm.n_synth_calls == 2                       # 第二组失败后不再发最终 reduce
    assert llm.calls[-1].startswith(_SINGLE_PROMPT_HEAD)


def test_epmc_deep_fallback_marks_truncated_by_total_cap_and_logs_reason(monkeypatch, tmp_path):
    """回归 xu2026Sepsis：EPMC 正文 63310 字（tail=''）分块深读失败回退单跳并截到 40000 字时，
    truncated_by_total_cap 必须为 True（不能被旧 pdf_ex 覆回 False），且 diag 与 warning 留痕。"""
    from loguru import logger as _lg
    from src.scholar import pdf_ingest as pi

    epmc_body = "x" * 63310
    monkeypatch.setattr(cr, "resolve_oa_pdf", lambda meta, email="", client=None, **kw: None)
    monkeypatch.setattr(cr, "europepmc_fulltext",
                        lambda doi=None, pmid=None, max_chars=40000, return_stats=False, return_tail=False, **kw:
                            (epmc_body, 63310, ""))
    monkeypatch.setattr(pi, "chunk_text", lambda *a, **k: ["chunk"] * 6)
    monkeypatch.setattr(pi, "deep_read_chunks", lambda *a, **k: [{"_chunk": i, "_error": True} for i in range(1, 7)])
    monkeypatch.setattr(pi, "synthesize_deep_read",
                        lambda *a, budget_info=None, **k: (budget_info.update({"synth_error": "全部块失败"}) if budget_info is not None else None) or (None, "", False))

    diag = {}
    warnings = []
    hid = _lg.add(lambda m: warnings.append(str(m)), level="WARNING")
    try:
        out = cr.close_read_segment(_seg(doi="10.2196/110368"), "ri", _DeepLLM(),
                                    scratch_dir=tmp_path, deep=True, max_chars=137400, diag=diag)
    finally:
        _lg.remove(hid)

    assert out is not None
    assert out.reading_depth == "single-call"
    assert out.body_chars == cr.AUTO_MAX_CHARS
    assert out.body_chars_raw == 63310
    assert out.truncated is True
    assert out.truncated_by_total_cap is True
    assert diag["deep_fallback_reason"] == "全部块失败"
    assert diag["deep_chunks_ok"] == 0 and diag["deep_chunks_total"] == 6
    assert any("分块深读失败，回退单跳" in w and "全部块失败" in w for w in warnings)


def test_close_read_segments_rolls_over_failed_fulltext_and_skips_redownload(monkeypatch):
    """回归：前排预解析命中全文但实下 403/EPMC 失败时，必须顺延到后续真全文论文；
    全部真全文不足 top_n 时，阶段 2 对失败项走 fulltext_mode='skip' 补摘要且不重下 PDF。"""
    from src.scholar.schema import CloseReading, CloseReadSection, CloseReadSentence

    class _OA:
        def __init__(self, url):
            self.pdf_url = url
            self.source = "unpaywall"

    # p0(1.0) / p1(0.9)：预解析命中但实下失败；p2(0.8)：真全文；p3(0.7)：无预解析
    segs = [
        PaperSegment(segment_id=i, paper_id=f"p{i}", priority_score=1.0 - i * 0.1,
                     original_abstract=f"Abstract {i}.",
                     metadata=PaperMetadata(paper_id=f"p{i}", title=f"T{i}", doi=f"10.1/p{i}"))
        for i in range(4)
    ]
    monkeypatch.setattr(cr, "resolve_oa_pdf",
                        lambda meta, email="", client=None, **kw:
                            _OA(f"http://x/{meta.paper_id}.pdf") if meta.paper_id in {"p0", "p1", "p2"} else None)
    monkeypatch.setattr(cr, "europepmc_pmcid", lambda **kw: None)

    calls = []

    def _fake_segment(seg, ri, llm, *, fulltext_mode="auto", diag=None, **kw):
        calls.append((seg.paper_id, fulltext_mode))
        if seg.paper_id in {"p0", "p1"} and fulltext_mode == "only":
            if diag is not None:
                diag.update(from_full_text=False, source=None, fulltext_unavailable=True)
            return None
        from_ft = (seg.paper_id == "p2")
        return CloseReading(
            from_full_text=from_ft,
            source="unpaywall" if from_ft else "abstract",
            sections=[CloseReadSection(heading="结论", sentences=[CloseReadSentence(text="ok", tag=None)])],
        )

    monkeypatch.setattr(cr, "close_read_segment", _fake_segment)

    # top_n=2：p0/p1 全文失败顺延给 p2（真全文），剩余 1 席由最高优先级 p0 以 fulltext_mode='skip' 补摘要
    done = cr.close_read_segments(segs, "ri", llm=None, top_n=2, prefer_full_text=True)
    assert done == 2
    assert calls == [
        ("p0", "only"),
        ("p1", "only"),
        ("p2", "only"),
        ("p0", "skip"),
    ]
    assert segs[2].close_reading is not None and segs[2].close_reading.from_full_text is True
    assert segs[0].close_reading is not None and segs[0].close_reading.from_full_text is False
    assert segs[1].close_reading is None and segs[3].close_reading is None


def test_fulltext_mode_only_epmc_and_skip_and_fallback_diag(monkeypatch, tmp_path):
    """覆盖 fulltext_mode='only' 下 PDF 失败但 EPMC 成功、'skip' 不触网、
    以及 deep_close_read 未写 synth_error 时的兜底文案。"""
    from src.scholar import pdf_ingest as pi

    # 1) only 模式：PDF 失败但 EPMC 成功 → 仍算全文
    monkeypatch.setattr(cr, "resolve_oa_pdf", lambda *a, **k: type("_OA", (), {"pdf_url": "http://x/a.pdf", "source": "unpaywall"})())
    monkeypatch.setattr(cr, "download_pdf", lambda *a, **k: None)
    monkeypatch.setattr(cr, "europepmc_fulltext", lambda *a, **k: ("EPMC body text.", 15, ""))
    out = cr.close_read_segment(_seg(), "ri", _DeepLLM(), scratch_dir=tmp_path, fulltext_mode="only")
    assert out is not None and out.from_full_text is True and out.source == "europepmc"

    # 2) skip 模式：完全不调 resolve_oa_pdf / download_pdf / europepmc_fulltext
    monkeypatch.setattr(cr, "resolve_oa_pdf", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should skip OA")))
    monkeypatch.setattr(cr, "download_pdf", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should skip download")))
    monkeypatch.setattr(cr, "europepmc_fulltext", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should skip EPMC")))
    monkeypatch.setattr(cr, "ncbi_pmc_fulltext", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should skip NCBI PMC")))
    diag_skip = {}
    out_skip = cr.close_read_segment(_seg(), "ri", _DeepLLM(), scratch_dir=tmp_path,
                                     fulltext_mode="skip", diag=diag_skip)
    assert out_skip is not None and out_skip.from_full_text is False and out_skip.source == "abstract"
    assert diag_skip["from_full_text"] is False and diag_skip["source"] == "abstract"

    # 3) synth_error 缺失时的兜底原因（有成功块 → "汇总返回空"）
    monkeypatch.setattr(pi, "chunk_text", lambda *a, **k: ["c1", "c2"])
    monkeypatch.setattr(pi, "deep_read_chunks", lambda *a, **k: [{"_chunk": 1}, {"_chunk": 2}])
    monkeypatch.setattr(pi, "synthesize_deep_read", lambda *a, **k: (None, "", False))
    diag_fb = {}
    assert cr.deep_close_read(_seg(), "body", "ri", _DeepLLM(), diag=diag_fb) is None
    assert diag_fb["deep_fallback_reason"] == "汇总返回空"
    assert diag_fb["deep_chunks_ok"] == 2 and diag_fb["deep_chunks_total"] == 2


def test_close_read_segments_llm_dead_and_non_ft_none_and_deferred(monkeypatch):
    from src.scholar.schema import CloseReading, CloseReadSection, CloseReadSentence

    class _OA:
        def __init__(self, url):
            self.pdf_url = url
            self.source = "unpaywall"

    def _mk_segs(m):
        return [
            PaperSegment(segment_id=i, paper_id=f"p{i}", priority_score=1.0 - i * 0.1,
                         original_abstract=f"abs {i}",
                         metadata=PaperMetadata(paper_id=f"p{i}", title=f"T{i}", doi=f"10.1/p{i}"))
            for i in range(m)
        ]

    # 1) llm_unavailable=True：中止阶段 1 且跳过阶段 2
    segs1 = _mk_segs(4)
    monkeypatch.setattr(cr, "resolve_oa_pdf", lambda meta, **kw: _OA(f"http://x/{meta.paper_id}.pdf") if meta.paper_id in {"p0", "p1"} else None)
    monkeypatch.setattr(cr, "europepmc_pmcid", lambda **kw: None)
    calls1 = []

    def _dead_seg(seg, ri, llm, *, fulltext_mode="auto", diag=None, **kw):
        calls1.append((seg.paper_id, fulltext_mode))
        if diag is not None:
            diag.update(from_full_text=True, llm_unavailable=True, llm_error="402 quota")
        return None

    monkeypatch.setattr(cr, "close_read_segment", _dead_seg)
    assert cr.close_read_segments(segs1, "ri", llm=None, top_n=2, prefer_full_text=True) == 0
    assert calls1 == [("p0", "only")]

    # 2) 返回 None 且未标 fulltext_unavailable：不顺延；阶段 2 对 failed_ft 保留 fulltext_unavailable
    segs2 = _mk_segs(3)
    calls2 = []
    diag2 = {}

    def _mixed_seg(seg, ri, llm, *, fulltext_mode="auto", diag=None, **kw):
        calls2.append((seg.paper_id, fulltext_mode))
        if seg.paper_id == "p0" and fulltext_mode == "only":
            if diag is not None:
                diag.update(from_full_text=False, fulltext_unavailable=True)
            return None
        if seg.paper_id == "p1" and fulltext_mode == "only":
            return None  # 未标 fulltext_unavailable → 占 llm_failed，不顺延
        return CloseReading(from_full_text=False, source="abstract",
                            sections=[CloseReadSection(heading="h", sentences=[CloseReadSentence(text="t", tag=None)])])

    monkeypatch.setattr(cr, "close_read_segment", _mixed_seg)
    done2 = cr.close_read_segments(segs2, "ri", llm=None, top_n=2, prefer_full_text=True, diag=diag2)
    assert done2 == 1
    assert calls2 == [("p0", "only"), ("p1", "only"), ("p0", "skip")]
    assert diag2["p0"]["fulltext_unavailable"] is True

    # 3) 兼容替身返回非全文 cr → 挂起至阶段 2 复用，不重复调 close_read_segment
    segs3 = _mk_segs(3)
    calls3 = []

    def _deferred_seg(seg, ri, llm, *, fulltext_mode="auto", diag=None, **kw):
        calls3.append((seg.paper_id, fulltext_mode))
        return CloseReading(from_full_text=False, source="abstract",
                            sections=[CloseReadSection(heading="h", sentences=[CloseReadSentence(text="t", tag=None)])])

    monkeypatch.setattr(cr, "close_read_segment", _deferred_seg)
    done3 = cr.close_read_segments(segs3, "ri", llm=None, top_n=1, prefer_full_text=True)
    assert done3 == 1
    assert calls3 == [("p0", "only"), ("p1", "only")]
    assert segs3[0].close_reading is not None and segs3[0].close_reading.from_full_text is False


def test_real_close_read_segment_only_mode_miss_and_end_to_end_rollover(monkeypatch, tmp_path):
    """不 mock close_read_segment：锁住 fulltext_mode='only' 在 PDF/EPMC 均失败时不调 LLM、
    写入 fulltext_unavailable 与 routes_suppressed，并端到端顺延至后续真全文篇。"""
    from src.scholar.fulltext import OAResult

    # 1) 单篇 real close_read_segment(fulltext_mode="only") 双失败 → 零 LLM 调用 + diag 留痕
    llm_single = _DeepLLM()
    monkeypatch.setattr(cr, "download_pdf", lambda *a, **k: None)
    monkeypatch.setattr(cr, "europepmc_fulltext", lambda *a, **k: (None, 0, ""))
    monkeypatch.setattr(cr, "ncbi_pmc_fulltext", lambda *a, **k: (None, 0, ""))
    oa_sup = OAResult(oa_status="green", pdf_url="https://blocked/p0.pdf",
                      source="unpaywall", extra={"routes_suppressed": 2})
    diag_only = {}
    res = cr.close_read_segment(_seg(paper_id="p0", doi="10.1/p0"), "ri", llm_single,
                                scratch_dir=tmp_path, oa=oa_sup, fulltext_mode="only", diag=diag_only)
    assert res is None
    assert llm_single.calls == []
    assert diag_only["from_full_text"] is False
    assert diag_only["source"] is None
    assert diag_only["fulltext_unavailable"] is True
    assert diag_only["routes_suppressed"] == 2

    # 2) 端到端 close_read_segments（不 mock close_read_segment）：p0 下载失败，顺延读 p1 真全文
    pdf_p1 = tmp_path / "p1.pdf"
    pdf_p1.write_bytes(b"%PDF-1.4 dummy")
    segs = [
        PaperSegment(segment_id=0, paper_id="p0", priority_score=1.0, original_abstract="Abs 0.",
                     metadata=PaperMetadata(paper_id="p0", title="T0", doi="10.1/p0")),
        PaperSegment(segment_id=1, paper_id="p1", priority_score=0.9, original_abstract="Abs 1.",
                     metadata=PaperMetadata(paper_id="p1", title="T1", doi="10.1/p1")),
    ]
    monkeypatch.setattr(
        cr, "resolve_oa_pdf",
        lambda meta, **kw: OAResult(oa_status="green", pdf_url=f"https://x/{meta.paper_id}.pdf", source="unpaywall"),
    )
    monkeypatch.setattr(cr, "download_pdf", lambda url, dest, **kw: pdf_p1 if "p1" in url else None)
    monkeypatch.setattr(cr, "_pdf_text_ex",
                        lambda path, max_chars=40000, page_max_chars=None: cr.PdfText(text="Full body of p1.", raw_chars=16, page_dropped=0, tail=""))
    llm_e2e = _DeepLLM()
    diag_e2e = {}
    done = cr.close_read_segments(segs, "ri", llm_e2e, top_n=1, scratch_dir=tmp_path,
                                  prefer_full_text=True, deep=False, diag=diag_e2e)
    assert done == 1
    assert len(llm_e2e.calls) == 1
    assert "T1" in llm_e2e.calls[0]
    assert segs[0].close_reading is None
    assert diag_e2e["p0"]["fulltext_unavailable"] is True
    assert segs[1].close_reading is not None and segs[1].close_reading.from_full_text is True
