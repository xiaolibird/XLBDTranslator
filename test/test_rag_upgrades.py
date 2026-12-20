# -*- coding: utf-8 -*-
"""RAG 引擎、合成接地与 benchmark 扩展升级的离线单测。"""
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
SCRIPTS = REPO / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import notes_search as ns  # noqa: E402
import rag_bench as rb  # noqa: E402
import build_topics as bt  # noqa: E402
from src.scholar import bm25_index as bi  # noqa: E402
from src.scholar import qa as Q  # noqa: E402
from src.scholar import reranker as rr  # noqa: E402
from src.scholar import topics as T  # noqa: E402
from src.scholar.synthesis_common import Evidence, ValidationReport  # noqa: E402
from src.scholar.vault import tokenize as vault_tokenize  # noqa: E402


def _make_store(records, mat=None, content_version="v-test"):
    records = list(records)
    if mat is None:
        rng = np.random.default_rng(7)
        mat = rng.normal(size=(len(records), 4)).astype(np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        mat = mat / norms

    class _StubStore:
        def __init__(self):
            self.records = records
            self.mat = mat
            self.model = "stub-embed"
            self.meta = {"content_version": content_version}
            self.search_calls = 0

        def search(self, query_vec, mask=None, top_k=50):
            self.search_calls += 1
            q = np.asarray(query_vec, dtype=np.float32)
            scores = self.mat @ q
            idx = np.arange(len(self.records)) if mask is None else np.nonzero(mask)[0]
            if len(idx) == 0:
                return []
            sub = scores[idx]
            order = np.argsort(-sub, kind="mergesort")
            if top_k > 0:
                order = order[:top_k]
            return [(int(idx[o]), float(sub[o])) for o in order]

    return _StubStore()


def _base_args(**overrides):
    ns_args = SimpleNamespace(
        role=None,
        tier=None,
        month=None,
        series=None,
        full_text_only=False,
        book=None,
        year_from=None,
        year_to=None,
        venue=None,
        tag=[],
        project=None,
        status="active",
        include_muted=False,
        include_archived=False,
        mode="hybrid",
        level="auto",
        min_score=0.45,
        rerank=False,
        rerank_pool=0,
        limit=10,
        paper_lanes="both",
    )
    for k, v in overrides.items():
        setattr(ns_args, k, v)
    return ns_args


# ---------------------------------------------------------------------------
# 1. bm25_index
# ---------------------------------------------------------------------------

def test_bm25_tokenize_cjk_alnum_and_superset():
    text = "Using MIMIC4 and GPT4 with ICD10 codes, F1=0.9, L2 norm; 黎曼流形优化与双曲嵌入"
    toks = bi.bm25_tokenize(text)
    base = vault_tokenize(text)
    assert toks[:len(base)] == base
    for expected in ("mimic4", "gpt4", "icd10", "f1", "l2", "流形", "形优", "优化", "双曲", "曲嵌"):
        assert expected in toks


def test_bm25_cache_version_3_and_rejects_v1(tmp_path):
    assert bi.BM25_CACHE_VERSION == 3
    idx = bi.BM25Index.build(["黎曼流形优化 ICD10"], content_version="cv1")
    cache_path = tmp_path / bi.BM25_CACHE_NAME
    idx.save(cache_path)
    loaded = bi.BM25Index.try_load(cache_path, "cv1", 1)
    assert loaded is not None

    import pickle
    payload = pickle.loads(cache_path.read_bytes())
    payload["version"] = 1
    cache_path.write_bytes(pickle.dumps(payload))
    assert bi.BM25Index.try_load(cache_path, "cv1", 1) is None


# ---------------------------------------------------------------------------
# 2. reranker MPS float16 + fallback
# ---------------------------------------------------------------------------

def test_reranker_mps_fp16_and_fallback(monkeypatch):
    calls = []

    class _FakeTensor:
        def __init__(self, vals):
            self._vals = list(vals)

        def view(self, *_args):
            return self

        def float(self):
            return self

        def cpu(self):
            return self

        def tolist(self):
            return list(self._vals)

    class _FakeEnc(dict):
        def to(self, dev):
            self["device"] = dev
            return self

    class _FakeModel:
        def __init__(self, fail_fp16=False):
            self.fail_fp16 = fail_fp16

        def to(self, *args, **kwargs):
            calls.append((args, kwargs))
            if self.fail_fp16 and "dtype" in kwargs:
                raise RuntimeError("fp16 unsupported")
            return self

        def eval(self):
            return self

        def __call__(self, **enc):
            return SimpleNamespace(logits=_FakeTensor([1.25, -0.5]))

    def _install_fake(mps_available=True, fail_fp16=False):
        calls.clear()
        rr._scorer = None
        rr._load_error = None
        fake_torch = types.ModuleType("torch")
        fake_torch.float16 = "float16-sentinel"
        fake_torch.backends = SimpleNamespace(
            mps=SimpleNamespace(is_available=lambda: mps_available)
        )
        fake_torch.no_grad = lambda: _NoopCtx()

        fake_hf = types.ModuleType("huggingface_hub")
        fake_hf.snapshot_download = lambda repo, local_files_only=True: "/fake/dir"

        fake_tr = types.ModuleType("transformers")
        fake_tr.AutoTokenizer = SimpleNamespace(
            from_pretrained=lambda d: (lambda pairs, **kw: _FakeEnc(pairs=pairs))
        )
        fake_tr.AutoModelForSequenceClassification = SimpleNamespace(
            from_pretrained=lambda d: _FakeModel(fail_fp16=fail_fp16)
        )

        monkeypatch.setitem(sys.modules, "torch", fake_torch)
        monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)
        monkeypatch.setitem(sys.modules, "transformers", fake_tr)

    class _NoopCtx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    try:
        _install_fake(mps_available=True, fail_fp16=False)
        scores = rr.rerank_scores("query", ["d1", "d2"])
        assert scores == [1.25, -0.5]
        assert any(kw.get("device") == "mps" and kw.get("dtype") == "float16-sentinel"
                   for _a, kw in calls)

        _install_fake(mps_available=True, fail_fp16=True)
        scores = rr.rerank_scores("query", ["d1", "d2"])
        assert scores == [1.25, -0.5]
        assert calls[0][1].get("dtype") == "float16-sentinel"
        assert calls[1][0] == ("mps",)

        _install_fake(mps_available=False, fail_fp16=False)
        scores = rr.rerank_scores("query", ["d1", "d2"])
        assert scores == [1.25, -0.5]
        assert calls[0][0] == ("cpu",)
    finally:
        rr._scorer = None
        rr._load_error = None


# ---------------------------------------------------------------------------
# 3. notes_search upgrades
# ---------------------------------------------------------------------------

def test_notes_search_single_matmul_and_stub_fallback():
    records = [
        {"id": "p:a", "citekey": "alpha2025", "level": "paper", "tier": "high",
         "year": 2025, "series": "manual", "text": "Alpha title\n一句话"},
        {"id": "ab:a", "citekey": "alpha2025", "level": "abstract", "tier": "high",
         "year": 2025, "series": "manual", "text": "Alpha title\n详细摘要"},
        {"id": "h:a:0", "citekey": "alpha2025", "level": "highlight", "role": "method",
         "section": "方法", "tier": "high", "year": 2025, "series": "manual",
         "text": "句级证据 alpha"},
    ]
    mat = np.array([
        [1.0, 0.0],
        [0.9, 0.0],
        [0.8, 0.0],
    ], dtype=np.float32)
    store = _make_store(records, mat=mat)
    cols = ns._get_store_cols(store)
    args = _base_args(mode="hybrid", level="auto", rerank=False)
    bm25 = ns._get_bm25_index(store)
    paper_meta = {r["citekey"]: r for r in records if r["level"] == "paper"}
    abstract_texts = {r["citekey"]: r["text"] for r in records if r["level"] == "abstract"}
    q_vec = np.array([1.0, 0.0], dtype=np.float32)
    base_mask = np.ones(len(records), dtype=bool)

    payload, shown, *_ = ns._execute_single_query(
        "alpha", store, args, Path("/tmp/db.sqlite3"), q_vec, base_mask,
        cols["levels"], bm25, {"alpha2025"}, paper_meta, abstract_texts, None,
    )
    assert store.search_calls == 0
    assert payload["shown"] == 1
    assert shown[0]["citekey"] == "alpha2025"

    # Stub without mat/vecs falls back to store.search
    class _NoMatStore:
        def __init__(self):
            self.records = records
            self.meta = {"content_version": "v-nomat"}
            self.calls = 0

        def search(self, qv, mask=None, top_k=50):
            self.calls += 1
            return [(i, 0.85) for i in np.nonzero(mask)[0]][:top_k]

    stub = _NoMatStore()
    assert ns._compute_all_cos(stub, "hybrid", q_vec) is None
    hits = ns._dense_top_k(stub, q_vec, base_mask, 10, all_cos=None)
    assert stub.calls == 1 and len(hits) == 3

    # store.vecs (attribute alias without .mat) is also supported for single matmul
    class _VecsStore:
        def __init__(self):
            self.records = records
            self.vecs = mat
            self.meta = {"content_version": "v-vecs"}
            self.search_calls = 0

        def search(self, *a, **kw):
            self.search_calls += 1
            return []

    vstore = _VecsStore()
    cos_v = ns._compute_all_cos(vstore, "hybrid", q_vec)
    assert cos_v is not None and cos_v.shape == (3,)
    assert len(ns._dense_top_k(vstore, q_vec, base_mask, 10, all_cos=cos_v)) == 3
    assert vstore.search_calls == 0


def test_store_cols_and_bm25_cache_eviction(monkeypatch):
    monkeypatch.setattr(ns, "_BM25_CACHE", {})
    stores = []
    for i in range(10):
        s = _make_store(
            [{"id": f"p:{i}", "citekey": f"ck{i}2025", "level": "paper", "text": f"doc {i}"}],
            mat=np.array([[1.0, 0.0]], dtype=np.float32),
            content_version=f"cv-{i}",
        )
        stores.append(s)
        cols1 = ns._get_store_cols(s)
        cols2 = ns._get_store_cols(s)
        assert cols1 is cols2
        ns._get_bm25_index(s)

    assert len(ns._BM25_CACHE) == ns._BM25_CACHE_MAX == 8
    first_key = (id(stores[0]), "cv-0", 1)
    assert first_key not in ns._BM25_CACHE

    # Changing content_version or record count invalidates cached BM25Index
    s9 = stores[9]
    idx_before = ns._get_bm25_index(s9)
    s9.meta["content_version"] = "cv-9-updated"
    idx_after = ns._get_bm25_index(s9)
    assert idx_after is not idx_before


def test_paper_bm25_dedup_and_citekey_lane():
    records = [
        {"id": "p:wang", "citekey": "wang2026Revisiting", "level": "paper", "year": 2026,
         "tier": "high", "text": "Chest X-ray bias\n前概率偏差"},
        {"id": "ab:wang", "citekey": "wang2026Revisiting", "level": "abstract", "year": 2026,
         "tier": "high", "text": "Chest X-ray bias\n详细摘要前概率偏差"},
        {"id": "p:other", "citekey": "other2024Model", "level": "paper", "year": 2024,
         "tier": "mid", "text": "Other paper\n其他模型"},
    ]
    # Note: wang has cosine 0.1 (<0.45), so ONLY citekey lane matches it;
    # other has cosine 0.85 (>=0.45), and query includes other2024Model so dense cosine stays.
    mat = np.array([
        [0.1, 0.0],
        [0.1, 0.0],
        [0.85, 0.0],
    ], dtype=np.float32)
    store = _make_store(records, mat=mat)
    cols = ns._get_store_cols(store)
    bm25 = ns._get_bm25_index(store)
    q_vec = np.array([1.0, 0.0], dtype=np.float32)
    base_mask = np.ones(len(records), dtype=bool)

    deduped = ns._dedup_hits_by_citekey([(0, 5.0), (1, 3.0), (2, 1.0)], records, top_k=10)
    assert deduped == [(0, 5.0), (2, 1.0)]

    # Exact citekey hits wang even though cosine is 0.1
    hits_exact = ns._paper_side_hits(
        store, base_mask, cols["levels"], "hybrid", q_vec,
        bi.bm25_tokenize("wang2026Revisiting"), 0.45,
        all_cos=mat @ q_vec, bm25_idx=bm25, query="wang2026Revisiting",
    )
    by_ck = {records[i]["citekey"]: (sc, kind) for i, sc, kind, _ss in hits_exact}
    assert "wang2026Revisiting" in by_ck
    assert by_ck["wang2026Revisiting"][1] == "rrf"

    # Prefix with 4-digit year hits wang; other has dense hit >=0.45 so keeps raw cosine
    hits_prefix = ns._paper_side_hits(
        store, base_mask, cols["levels"], "hybrid", q_vec,
        bi.bm25_tokenize("wang2026 other2024Model"), 0.45,
        all_cos=mat @ q_vec, bm25_idx=bm25, query="wang2026 other2024Model",
    )
    by_ck2 = {records[i]["citekey"]: (sc, kind) for i, sc, kind, _ss in hits_prefix}
    assert "wang2026Revisiting" in by_ck2
    assert by_ck2["other2024Model"] == pytest.approx((0.85, "cosine")) or by_ck2["other2024Model"][1] == "cosine"

    # Mask is respected by citekey lane
    masked_out = np.array([False, False, True], dtype=bool)
    assert ns._citekey_hits(store, masked_out & (cols["levels"] == "paper"),
                            masked_out & (cols["levels"] == "abstract"),
                            "wang2026Revisiting") == []


def test_citekey_pin_survives_reranker(monkeypatch):
    """Exact and year-prefixed citekey matches stay pinned at #1 even when reranker prefers distractors."""
    records = [
        {"id": "p:ck", "citekey": "fei2025Survey", "level": "paper", "year": 2025,
         "tier": "mid", "text": "Unrelated title\n摘要"},
        {"id": "p:d1", "citekey": "other2024One", "level": "paper", "year": 2024,
         "tier": "high", "text": "Distractor 1\n高分干扰"},
        {"id": "h:d1:0", "citekey": "other2024One", "level": "highlight", "role": "citable",
         "section": "S1", "tier": "high", "year": 2024, "text": "fei2025Survey distractor evidence"},
    ]
    # Distractor beats fei2025Survey on cosine (0.95 vs 0.10) AND on reranker (5.0 vs -4.0)
    mat = np.array([
        [0.10, 0.0],
        [0.95, 0.0],
        [0.95, 0.0],
    ], dtype=np.float32)
    store = _make_store(records, mat=mat)
    cols = ns._get_store_cols(store)
    bm25 = ns._get_bm25_index(store)
    paper_meta = {r["citekey"]: r for r in records if r["level"] == "paper"}
    q_vec = np.array([1.0, 0.0], dtype=np.float32)
    base_mask = np.ones(len(records), dtype=bool)

    monkeypatch.setattr(ns, "_call_reranker", lambda _q, docs: [-4.0 if "Unrelated" in d else 5.0 for d in docs])

    for q in ("fei2025Survey", "fei2025"):
        payload, shown, *_ = ns._execute_single_query(
            q, store, _base_args(mode="hybrid", level="auto", rerank=True, limit=1, rerank_pool=0),
            Path("/tmp/db.sqlite3"), q_vec, base_mask, cols["levels"], bm25,
            {"other2024One"}, paper_meta, {}, None,
        )
        assert shown[0]["citekey"] == "fei2025Survey"
        assert "_ck_tier" not in payload["results"][0]

        _, shown_pool, *_ = ns._execute_single_query(
            q, store, _base_args(mode="hybrid", level="auto", rerank=True, limit=1, rerank_pool=5),
            Path("/tmp/db.sqlite3"), q_vec, base_mask, cols["levels"], bm25,
            {"other2024One"}, paper_meta, {}, None,
        )
        assert shown_pool[0]["citekey"] == "fei2025Survey"


def test_structured_filters_and_paper_meta_status(tmp_path):
    records = [
        {"id": "p:a", "citekey": "a2020", "level": "paper", "year": 2020, "text": "Paper A"},
        {"id": "p:b", "citekey": "b2023", "level": "paper", "year": 2023, "text": "Paper B"},
        {"id": "p:c", "citekey": "c2025", "level": "paper", "year": 2025, "text": "Paper C"},
    ]
    store = _make_store(records)
    index_by_ck = {
        "a2020": {"year": 2020, "journal": "Nature Medicine", "tags": ["mnar", "ehr"], "project": "proj1"},
        "b2023": {"year": 2023, "journal": "ICML", "tags": ["mnar"], "project": "proj2"},
        "c2025": {"year": 2025, "journal": "JAMA", "tags": ["ehr"], "project": "proj1"},
    }
    pm_sidecar = {
        "a2020": {"status": "active"},
        "b2023": {"status": "muted"},
        "c2025": {"status": "archived"},
    }

    # Missing paper_meta.json defaults everything to active (zero regression)
    assert ns._load_paper_meta_sidecar(tmp_path) == {}
    pm_file = tmp_path / "paper_meta.json"
    pm_file.write_text(json.dumps({"papers": pm_sidecar}), encoding="utf-8")
    loaded_pm = ns._load_paper_meta_sidecar(tmp_path)
    assert loaded_pm["a2020"]["status"] == "active"
    assert loaded_pm["b2023"]["status"] == "muted"
    assert loaded_pm["c2025"]["status"] == "archived"

    m_all_default = ns._build_mask(store, _base_args(), paper_meta_sidecar={}, index_by_ck=index_by_ck)
    assert list(m_all_default) == [True, True, True]

    # Active only excludes muted/archived
    m_active = ns._build_mask(store, _base_args(status="active"),
                              paper_meta_sidecar=pm_sidecar, index_by_ck=index_by_ck)
    assert list(m_active) == [True, False, False]

    m_inc_muted = ns._build_mask(store, _base_args(status="active", include_muted=True),
                                 paper_meta_sidecar=pm_sidecar, index_by_ck=index_by_ck)
    assert list(m_inc_muted) == [True, True, False]

    m_inc_arch = ns._build_mask(store, _base_args(status="active", include_archived=True),
                                paper_meta_sidecar=pm_sidecar, index_by_ck=index_by_ck)
    assert list(m_inc_arch) == [True, False, True]

    # Year + venue + multi-tag AND + project with status=all
    assert list(ns._build_mask(
        store, _base_args(status="all", year_from=2022, year_to=2024),
        paper_meta_sidecar=pm_sidecar, index_by_ck=index_by_ck,
    )) == [False, True, False]
    assert list(ns._build_mask(
        store, _base_args(status="all", venue="nature"),
        paper_meta_sidecar=pm_sidecar, index_by_ck=index_by_ck,
    )) == [True, False, False]
    assert list(ns._build_mask(
        store, _base_args(status="all", tag=["mnar", "ehr"]),
        paper_meta_sidecar=pm_sidecar, index_by_ck=index_by_ck,
    )) == [True, False, False]
    assert list(ns._build_mask(
        store, _base_args(status="all", project="proj1"),
        paper_meta_sidecar=pm_sidecar, index_by_ck=index_by_ck,
    )) == [True, False, True]


def test_rerank_pool_and_orphan_fallback(monkeypatch):
    # 4 papers: a (0.90), b (0.80), c (0.70), d (0.20, BELOW min_score 0.45)
    records = [
        {"id": "h:a", "citekey": "a2025", "level": "highlight", "role": "method",
         "section": "方法", "text": "alpha method text"},
        {"id": "p:b", "citekey": "b2025", "level": "paper", "text": "Beta\nbeta"},
        {"id": "p:c", "citekey": "c2025", "level": "paper", "text": "Gamma\ngamma"},
        {"id": "p:d", "citekey": "d2025", "level": "paper", "text": "Delta\ndelta"},
    ]
    mat = np.array([[0.90], [0.80], [0.70], [0.20]], dtype=np.float32)
    store = _make_store(records, mat=mat)
    cols = ns._get_store_cols(store)
    q_vec = np.array([1.0], dtype=np.float32)
    mask = np.ones(len(records), dtype=bool)
    # Note: a2025 has NO "paper" record in paper_meta -> exercises orphan fallback too!
    paper_meta = {r["citekey"]: r for r in records if r["level"] == "paper"}

    seen_docs = []

    def _fake_reranker(query, docs):
        seen_docs.append(list(docs))
        # Give gamma (c2025) highest logit whenever present
        return [10.0 if "Gamma" in d else (5.0 if "Beta" in d else 1.0) for d in docs]

    monkeypatch.setattr(ns, "_call_reranker", _fake_reranker)

    # Pure rerank (--rerank-pool 0, --limit 2): only a and b are reranked; c cannot enter!
    args0 = _base_args(mode="dense", rerank=True, rerank_pool=0, limit=2)
    _, shown0, *_ = ns._execute_single_query(
        "q", store, args0, Path("/tmp/db.sqlite3"), q_vec, mask, cols["levels"],
        None, {"a2025"}, paper_meta, {}, None,
    )
    assert len(seen_docs[-1]) == 2
    assert [r["citekey"] for r in shown0] == ["b2025", "a2025"]

    # Pool widening (--rerank-pool 4, --limit 2): cosine gate drops d2025, c2025 enters pool and wins!
    args4 = _base_args(mode="dense", rerank=True, rerank_pool=4, limit=2)
    _, shown4, *_ = ns._execute_single_query(
        "q", store, args4, Path("/tmp/db.sqlite3"), q_vec, mask, cols["levels"],
        None, {"a2025"}, paper_meta, {}, None,
    )
    assert len(seen_docs[-1]) == 3  # d2025 stayed excluded by cosine min_score=0.45
    assert [r["citekey"] for r in shown4] == ["c2025", "b2025"]


# ---------------------------------------------------------------------------
# 4. Synthesis grounding (topics + qa + build_topics)
# ---------------------------------------------------------------------------

def test_title_rendering_no_citekey_leak():
    e1 = Evidence(
        ref="E1", citekey="wang2026Revisiting", text="胸片模型性能下降 20%",
        role="citable", section="结果", note_file="n.md", note_line=1, score=0.9,
        year=2026, title="Revisiting Pre-test Probability",
    )
    e_leak = Evidence(
        ref="E2", citekey="secretKey2025", text="文本内容",
        role="citable", section="结果", note_file="n.md", note_line=2, score=0.8,
        year=2025, title="论文 secretKey2025",
    )
    out_t = T.render_evidence_block([e1, e_leak])
    assert "《Revisiting Pre-test Probability》" in out_t
    assert "secretKey2025" not in out_t
    assert "wang2026Revisiting" not in out_t

    tpl = "Q={{QUESTION}}\nRI={{RESEARCH_INTERESTS}}\nE={{EVIDENCE_BLOCK}}\nP={{PREVIOUS_ANSWER}}"
    prompt_qa = Q.build_qa_prompt(
        "问题?",
        [Evidence(ref="E1", citekey="wang2026Revisiting", text="内容",
                  role="citable", section="结果", note_file="n.md", note_line=1, score=0.9)],
        tpl,
        titles={"wang2026Revisiting": "Revisiting Chest X-Ray"},
    )
    assert "《Revisiting Chest X-Ray》" in prompt_qa
    assert "wang2026Revisiting" not in prompt_qa


def test_topics_retrieve_evidence_hybrid_respects_cosine_gate():
    records = [
        {"id": "h:1", "citekey": "p1", "level": "highlight", "role": "citable",
         "section": "结果", "text": "Alpha dense baseline sentence", "year": 2024},
        {"id": "h:2", "citekey": "p2", "level": "highlight", "role": "citable",
         "section": "结果", "text": "Rare MIMIC4 ICD10 keyword match", "year": 2024},
        {"id": "h:3", "citekey": "p3", "level": "highlight", "role": "citable",
         "section": "结果", "text": "Offtopic MIMIC4 low cosine", "year": 2024},
    ]
    # TOPICS_RELATIVE_ALPHA = 0.85 -> eff_min = max(0.45, 0.85 * 0.80) = 0.68
    # h:1=0.80, h:2=0.72 (>= eff_min 0.68, missed when per_query_k=1),
    # h:3=0.50 (< eff_min, MUST be rejected despite matching BM25!)
    mat = np.array([[0.80], [0.72], [0.50]], dtype=np.float32)
    store = _make_store(records, mat=mat)
    embed = SimpleNamespace(embed=lambda qs: [np.array([1.0], dtype=np.float32) for _ in qs])
    spec = T.TopicSpec(
        slug="test-topic", title="T", question="Q",
        queries=["MIMIC4 ICD10"], roles=["citable"],
        exclude_sections=["对我研究的联想"], max_evidence=10,
    )
    evs_dense = T.retrieve_evidence(spec, store, embed, min_sim=0.45, per_query_k=1, hybrid=False)
    assert [e.citekey for e in evs_dense] == ["p1"]

    evs_hybrid = T.retrieve_evidence(spec, store, embed, min_sim=0.45, per_query_k=1, hybrid=True)
    assert [e.citekey for e in evs_hybrid] == ["p1", "p2"]
    assert all(e.score >= 0.68 for e in evs_hybrid)


def test_render_generated_block_ungrounded_warning():
    spec = T.TopicSpec(slug="s", title="Topic", question="Question?", queries=["q"])
    evs = [Evidence(
        ref="E1", citekey="a2024", text="auc=0.81",
        role="citable", section="结果", note_file="n.md", note_line=1, score=0.8,
    )]
    syn = {
        "summary": "summary",
        "sections": [{"heading": "H", "claims": [{"text": "claim 99%", "refs": ["E1"]}]}],
        "disputes": [],
        "gaps": [],
    }
    rep_bad = ValidationReport(ungrounded_claims=1, ungrounded_numbers=1)
    md_bad = T.render_generated_block(spec, syn, evs, report=rep_bad)
    assert "⚠️ 数字接地提示" in md_bad and "1 条论断" in md_bad

    rep_ok = ValidationReport(ungrounded_claims=0, ungrounded_numbers=0)
    md_ok = T.render_generated_block(spec, syn, evs, report=rep_ok)
    assert "⚠️ 数字接地提示" not in md_ok


def test_build_topics_audit_reports_residual_refs(tmp_path, monkeypatch, capsys):
    notes_dir = tmp_path / "notes"
    topics_dir = notes_dir / "topics"
    topics_dir.mkdir(parents=True)
    index_path = notes_dir / "literature_index.json"
    index_path.write_text(json.dumps({
        "generated_at": "2026-10-01T00:00:00",
        "papers": [{"citekey": "a2024", "highlights": [{"text": "evidence line"}]}],
    }), encoding="utf-8")
    page_path = topics_dir / "bad.md"
    page_path.write_text(
        "---\ntopic: bad\ntitle: Bad\n---\n\n正文误留了 E99 [@a2024] 没有回译。\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "topics.yaml"
    cfg.write_text("topics:\n  - slug: bad\n    title: Bad\n    question: q\n    queries: [q]\n",
                   encoding="utf-8")

    class FakeScholarSettings:
        processing = SimpleNamespace(notes_dir=notes_dir, research_interests="MNAR")
        llm = SimpleNamespace(embedding_model="stub", model="stub", fallback_models=[])

        @classmethod
        def from_env_file(cls, path):
            return cls()

    monkeypatch.setattr(bt, "load_scholar_settings", lambda *a, **kw: FakeScholarSettings())
    monkeypatch.setattr(bt, "repo_path", lambda p: Path(p))
    monkeypatch.setattr(sys, "argv", [
        "build_topics.py", "--topics-config", str(cfg), "--audit",
    ])
    rc = bt.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert "残留" in out and "E99" in out

    page_path.write_text(
        "---\ntopic: bad\ntitle: Bad\n---\n\n干净论断 [@a2024]。\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", [
        "build_topics.py", "--topics-config", str(cfg), "--audit",
    ])
    rc_clean = bt.main()
    capsys.readouterr()
    assert rc_clean == 0


# ---------------------------------------------------------------------------
# 5. rag_bench upgrades & extended suite
# ---------------------------------------------------------------------------

def test_rag_bench_extended_suite_and_batch(monkeypatch, capsys):
    ext = rb.load_cases(rb.DEFAULT_EXTENDED_CASES)
    assert 12 <= len(ext) <= 15
    ext_types = {c["type"] for c in ext}
    assert {"cjk_phrase", "citekey_lookup", "filtered"}.issubset(ext_types)

    std = rb.load_cases(rb.DEFAULT_CASES)
    assert not ({c["id"] for c in std} & {c["id"] for c in ext})

    seen_cmds = []

    def _fake_subproc_run(cmd, **_kw):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"results": [{"citekey": "fei2025Survey"}]}),
            stderr="",
        )

    monkeypatch.setattr(rb.subprocess, "run", _fake_subproc_run)
    rb.run_one("q", "hybrid", "auto", 10)
    assert "--rerank-pool" not in seen_cmds[-1]
    rb.run_one("q", "hybrid", "auto", 10, rerank_pool=30)
    assert "--rerank-pool" in seen_cmds[-1] and "30" in seen_cmds[-1]

    # Batch run preserves case order even across different filter signatures
    batch_cases = [
        {"id": "b1", "type": "cjk_phrase", "query": "first query", "gold": ["ckA"]},
        {"id": "b2", "type": "filtered", "query": "filtered query", "year_from": 2024, "gold": ["ckB"]},
        {"id": "b3", "type": "cjk_phrase", "query": "third query", "gold": ["ckC"]},
    ]

    def _fake_batch_run(cmd, **_kw):
        seen_cmds.append(list(cmd))
        batch_file = Path(cmd[cmd.index("--batch") + 1])
        lines = [ln for ln in batch_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if "--year-from" in cmd:
            out_lines = [json.dumps({"results": [{"citekey": "ckB"}]})]
        else:
            out_lines = [
                json.dumps({"results": [{"citekey": "ckA"}]}),
                json.dumps({"results": [{"citekey": "ckC"}]}),
            ]
        assert len(lines) == len(out_lines)
        return SimpleNamespace(returncode=0, stdout="\n".join(out_lines) + "\n", stderr="")

    monkeypatch.setattr(rb.subprocess, "run", _fake_batch_run)
    res = rb.run_batch(batch_cases, "hybrid", "auto", 10, rerank_pool=25)
    assert res == [(["ckA"], None), (["ckB"], None), (["ckC"], None)]
    assert len([c for c in seen_cmds if "--batch" in c]) == 2

    # CLI end-to-end: --suite extended --batch --rerank-pool 20 --json
    def _fake_ext_batch_run(cmd, **_kw):
        batch_file = Path(cmd[cmd.index("--batch") + 1])
        lines = [ln for ln in batch_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert "--rerank-pool" in cmd and "20" in cmd
        out_lines = [json.dumps({"results": [{"citekey": "fei2025Survey"}]}) for _ in lines]
        return SimpleNamespace(returncode=0, stdout="\n".join(out_lines) + "\n", stderr="")

    monkeypatch.setattr(rb.subprocess, "run", _fake_ext_batch_run)
    monkeypatch.setattr(sys, "argv", [
        "rag_bench.py", "--suite", "extended", "--batch", "--rerank-pool", "20", "--json",
    ])
    capsys.readouterr()
    assert rb.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["_overall"]["n"] == len(ext)

    # CLI --suite all loads std + ext
    monkeypatch.setattr(rb, "run_batch", lambda cases, *_a, **_kw: [(["fei2025Survey"], None)] * len(cases))
    monkeypatch.setattr(sys, "argv", ["rag_bench.py", "--suite", "all", "--batch", "--json"])
    assert rb.main() == 0
    report_all = json.loads(capsys.readouterr().out)
    assert report_all["summary"]["_overall"]["n"] == len(std) + len(ext)
