# -*- coding: utf-8 -*-
"""近邻标定从向量库的摘要记录构造查询。"""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from src.scholar.embed_store import ABSTRACTS_NAME  # noqa: E402


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "calibrate_digest_neighbors", REPO / "scripts" / "calibrate_digest_neighbors.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MOD = _load_script()


@pytest.fixture
def wired(tmp_path, monkeypatch):
    settings = SimpleNamespace(processing=SimpleNamespace(notes_dir=tmp_path),
                               llm=SimpleNamespace(embedding_model="stub"))
    monkeypatch.setattr(MOD, "load_scholar_settings", Mock(return_value=settings))
    store = Mock(records=[{"citekey": ck, "level": "paper", "text": ck} for ck in "abc"])
    monkeypatch.setattr(MOD.VectorStore, "load", Mock(return_value=store))
    monkeypatch.setattr(sys, "argv", ["calibrate_digest_neighbors.py"])
    return store


def test_missing_abstract_chunks_exit_2(wired, capsys):
    assert MOD.main() == 2
    assert "向量库中没有摘要" in capsys.readouterr().err


def test_abstract_chunks_supply_queries_without_sidecar(wired, tmp_path, monkeypatch):
    (tmp_path / ABSTRACTS_NAME).write_text("{", encoding="utf-8")
    wired.records.extend({"citekey": ck, "level": "abstract", "text": f"{ck}\nsummary\nabstract {ck}"}
                         for ck in "abc")
    wired.search.return_value = [(0, 0.9), (1, 0.8), (2, 0.5)]
    monkeypatch.setattr(MOD, "_topic_paper_sets", lambda _: {"one": {"a": 2, "b": 1}, "two": {"c": 1}})
    client = Mock()
    client.embed.return_value = [[1.0]]
    monkeypatch.setattr(MOD, "EmbeddingClient", Mock(return_value=client))
    assert MOD.main() == 0
    client.embed.assert_any_call(["a\nabstract a"])
