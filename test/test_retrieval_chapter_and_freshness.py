import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from src.scholar.embed_store import VectorStore, chunks_from_index
from src.scholar.synthesis_store import SYNTHESIS_DB_NAME, SynthesisStore, sync_synthesis_store
from src.scholar import embed_store as es
import scripts.notes_search as ns


def _paper(citekey="book2025", **extra):
    entry = {
        "citekey": citekey, "title": "A Book", "one_line": "overview",
        "entry_type": "book", "duplicate_of": None, "highlights": [],
        "dedup_key": "doi:10.1/book", "year": 2025, "series": "book",
    }
    entry.update(extra)
    return entry


def test_abstract_key_fallback_survives_dedup_upgrade():
    index = {"papers": [_paper(dedup_key="doi:10.1/book", title="A Book")]}
    chunks = chunks_from_index(index, {"title:abook": "legacy abstract"})
    assert any(c.id == "ab:book2025" and "legacy abstract" in c.text for c in chunks)


def test_chapter_lane_and_evidence_payload():
    records = [
        {"id": "p:b", "citekey": "book2025", "level": "paper", "text": "A Book\noverview",
         "tier": "high", "year": 2025, "series": "book"},
        {"id": "ch:b:01", "citekey": "book2025", "level": "chapter", "text": "Ch.1 · pp.1-10 · Missingness",
         "chapter": "Ch.1 · pp.1-10 · Missingness", "tier": "high", "year": 2025, "series": "book"},
    ]
    store = type("Store", (), {})()
    store.records = records
    store.mat = np.array([[1., 0.], [0., 1.]], dtype=np.float32)
    store.meta = {"content_version": "audit"}
    args = SimpleNamespace(mode="dense", level="paper", min_score=0.1, paper_lanes="both",
                           role=None, book=None, rerank=False, rerank_pool=0, limit=10,
                           evidence_only=False, tier=None, month=None, series=None,
                           full_text_only=False, year_from=None, year_to=None, venue=None,
                           tag=[], project=None, status="active", include_muted=False,
                           include_archived=False)
    mask = np.ones(2, dtype=bool)
    cols = ns._get_store_cols(store)
    payload, shown, *_ = ns._execute_single_query(
        "Missingness", store, args, Path("/tmp/db"), np.array([0., 1.], dtype=np.float32),
        mask, cols["levels"], None, set(), {"book2025": records[0]}, {}, None,
    )
    assert payload["evidence_searched"] is False
    assert shown[0]["paper_src"] == "chapter"
    assert payload["results"][0]["chapter"] == "Ch.1 · pp.1-10 · Missingness"


def test_freshness_warning_accepts_abstract_timestamp():
    store = object.__new__(VectorStore)
    store.meta = {"source_generated_at": "2026-01-01T00:00:00",
                  "abstracts_generated_at": "2026-01-01T00:00:00"}
    assert store.freshness_warning("2026-01-01T00:00:00", "2026-01-02T00:00:00")


def test_synthesis_meta_tracks_source_mtime_and_load_drops_deleted(tmp_path):
    topics = tmp_path / "topics"
    topics.mkdir()
    page = topics / "one.md"
    page.write_text("---\ntopic: one\nevidence_status: ok\n---\nbody", encoding="utf-8")

    class Client:
        model = "dummy"
        def embed(self, texts, batch_size=32):
            return np.ones((len(texts), 2), dtype=np.float32)

    sync_synthesis_store(tmp_path, Client())
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / SYNTHESIS_DB_NAME))
    meta = dict(conn.execute("select key,value from meta"))
    conn.execute("delete from pages where path='topics/one.md'")
    conn.commit()
    conn.close()
    assert meta["source_max_mtime"]
    assert SynthesisStore.load(tmp_path / SYNTHESIS_DB_NAME).pages == []


def test_synthesis_load_ignores_weekly_and_flags_updated_topic(tmp_path, caplog):
    import os
    import time

    topics = tmp_path / "topics"
    weekly = topics / "weekly"
    qa = topics / "qa"
    weekly.mkdir(parents=True)
    qa.mkdir(parents=True)
    topic_page = topics / "one.md"
    topic_page.write_text("---\ntopic: one\nevidence_status: ok\n---\nbody", encoding="utf-8")
    stub_page = topics / "stub.md"
    stub_page.write_text("---\ntopic: stub\nevidence_status: insufficient\n---\nbody", encoding="utf-8")
    weekly_page = weekly / "2026-12-14.md"
    weekly_page.write_text("---\ntitle: weekly\n---\nbody", encoding="utf-8")
    now = time.time()
    os.utime(topic_page, (now - 30, now - 30))
    os.utime(stub_page, (now - 10, now - 10))
    os.utime(weekly_page, (now, now))

    class Client:
        model = "dummy"
        def embed(self, texts, batch_size=32):
            return np.ones((len(texts), 2), dtype=np.float32)

    sync_synthesis_store(tmp_path, Client())
    import src.scholar.synthesis_store as ss
    warnings = []
    orig_warn = ss.logger.warning
    ss.logger.warning = lambda msg, *a, **k: warnings.append(msg.format(*a, **k) if a else str(msg))
    try:
        SynthesisStore.load(tmp_path / SYNTHESIS_DB_NAME)
        assert not warnings, f"weekly/stub pages should not trigger stale warning: {warnings}"
        os.utime(topic_page, (now + 10, now + 10))
        SynthesisStore.load(tmp_path / SYNTHESIS_DB_NAME)
        assert any("比二阶向量库更新" in w for w in warnings)
    finally:
        ss.logger.warning = orig_warn


def test_notes_search_evidence_only_and_level_paper_semantics(tmp_path, monkeypatch, capsys):
    import pytest
    import sys

    records = [
        {"id": "p:k1", "citekey": "k1", "level": "paper", "text": "Target Title\none line",
         "tier": "high", "year": 2025, "note_file": "n.md", "note_line": 1},
        {"id": "h:k1:citable:1:0", "citekey": "k1", "level": "highlight", "text": "unrelated sentence",
         "role": "citable", "section": "sec", "tier": "high", "year": 2025,
         "note_file": "n.md", "note_line": 2},
    ]
    store = VectorStore(
        meta={"model": "test", "dim": "2"},
        records=records,
        mat=np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32),
    )

    class FakeClient:
        def __init__(self, *a, **k):
            self.model = "test"
        def embed(self, queries):
            return np.tile(np.array([[1.0, 0.0]], dtype=np.float32), (len(queries), 1))
        def close(self):
            pass

    (tmp_path / "literature_index.json").write_text(json.dumps({"generated_at": "2026-01-01"}), encoding="utf-8")
    (tmp_path / "embeddings.sqlite3").write_bytes(b"")
    monkeypatch.setattr(ns, "load_scholar_settings", lambda *a, **k: SimpleNamespace(
        processing=SimpleNamespace(notes_dir=tmp_path),
        llm=SimpleNamespace(embedding_model="test"),
    ))
    monkeypatch.setattr(ns, "resolve_embedding_base_url", lambda *a, **k: "http://127.0.0.1:1")
    monkeypatch.setattr(ns, "EmbeddingClient", FakeClient)
    monkeypatch.setattr(VectorStore, "load", classmethod(lambda cls, *a, **k: store))
    monkeypatch.setattr(ns, "SynthesisStore", SimpleNamespace(load=lambda *a, **k: None))

    # --level paper --evidence-only rejected with exit 2
    monkeypatch.setattr(sys, "argv", ["notes_search.py", "Target", "--level", "paper", "--evidence-only"])
    with pytest.raises(SystemExit) as ei:
        ns.main()
    assert ei.value.code == 2
    capsys.readouterr()

    # --level paper text output does not claim the paper lacks sentence evidence
    monkeypatch.setattr(sys, "argv", ["notes_search.py", "Target", "--level", "paper", "--mode", "dense", "--min-score", "0.5", "--no-rerank"])
    assert ns.main() == 0
    out = capsys.readouterr().out
    assert "该篇无精读句级证据" not in out
    assert "本次未检索句级证据" in out

    # paper has unrelated highlight, only title hit: --cite warns, --evidence-only excludes
    monkeypatch.setattr(sys, "argv", ["notes_search.py", "Target", "--mode", "dense", "--min-score", "0.5", "--no-rerank", "--cite"])
    assert ns.main() == 0
    captured = capsys.readouterr()
    assert "@k1" in captured.out
    assert "仅命中题录/摘要" in captured.err

    monkeypatch.setattr(sys, "argv", ["notes_search.py", "Target", "--mode", "dense", "--min-score", "0.5", "--no-rerank", "--evidence-only", "--cite"])
    assert ns.main() == 1
    capsys.readouterr()
