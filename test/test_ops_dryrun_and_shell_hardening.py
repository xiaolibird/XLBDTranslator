"""运维入口的干跑、批处理退出状态与资源释放。"""
import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import build_topics, read_pdf, verify_deepread_batch
from src.scholar import embed_store, embeddings, notes, pdf_ingest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _command(tmp_path, name, body):
    path = tmp_path / name
    path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")


def test_render_uses_library_bibliography_and_reports_failure(tmp_path):
    env = _command(tmp_path, "pandoc", '''
echo "$@" >> "$0.args"
if [[ "$1" == */bad.md ]]; then echo "invalid input" >&2; exit 2; fi
''')
    (tmp_path / "good.md").touch()
    (tmp_path / "bad.md").touch()
    (tmp_path / "references.json").touch()
    library = tmp_path / "all_references.json"
    library.touch()
    cmd = ["bash", SCRIPTS / "render_notes.sh", tmp_path]
    result = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert "成功 1 / 失败 1" in result.stdout
    assert "invalid input" in result.stderr and "bad.md" in result.stderr
    args = tmp_path / "pandoc.args"
    assert args.read_text().count(f"--bibliography={library}") == 2
    library.unlink()
    (tmp_path / "bad.md").unlink()
    subprocess.run(cmd, env=env, check=True)
    assert f"--bibliography={tmp_path}/references.json" in args.read_text()


def test_monthly_backfill_continues_after_failure(tmp_path):
    env = _command(tmp_path, "python", '[[ "$4" != 2026-01 ]]')
    result = subprocess.run(["bash", SCRIPTS / "monthly_backfill.sh",
                             "--since", "2026-01", "--until", "2026-02"],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert "成功 1 / 失败 1" in result.stdout


@pytest.mark.parametrize("job", ["confirm", "embed_sync", "inventory_resume", "vault_sync", "weekly_ingest"])
def test_install_explains_missing_python(tmp_path, job):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = shutil.copy(SCRIPTS / f"install_{job}.sh", scripts)
    index = tmp_path / "output/scholar_notes/literature_index.json"
    inventory = index.parent / "_inventory"
    inventory.mkdir(parents=True)
    index.touch()
    (inventory / "missing_ids_sample.json").touch()
    for tool in ("dirname", "id", "ls"):
        (tmp_path / tool).symlink_to(shutil.which(tool))
    result = subprocess.run(["/bin/bash", script, tmp_path], capture_output=True, text=True,
                            env={"PATH": str(tmp_path), "HOME": str(tmp_path),
                                 "INVENTORY_EMAIL": "user@example.org"})
    assert result.returncode == 1
    assert "未找到 python3" in result.stderr


def test_topic_dry_run_leaves_cooldown_untouched_and_skips_are_neutral(tmp_path, monkeypatch):
    bt = build_topics
    specs = [SimpleNamespace(slug=k, title=k) for k in ("a", "b", "c", "d")]
    monkeypatch.setattr(sys, "argv", ["build_topics.py", "--dry-run", "--topics-config", "topics.yaml"])
    monkeypatch.setattr(bt.T, "load_topic_specs", lambda _: specs)
    settings = SimpleNamespace(processing=SimpleNamespace(notes_dir=tmp_path, research_interests="topic"),
                               llm=SimpleNamespace(embedding_model="stub"))
    monkeypatch.setattr(bt, "load_scholar_settings", Mock(return_value=settings))
    monkeypatch.setattr(bt, "_load_index", lambda _: {})
    monkeypatch.setattr(bt.T, "load_prompt_template", lambda _: "")
    store = Mock(model="stub")
    store.freshness_warning.return_value = ""
    monkeypatch.setattr(bt.VectorStore, "load", Mock(return_value=store))
    client = Mock()
    client.probe.return_value = {"model": "stub"}
    monkeypatch.setattr(bt, "EmbeddingClient", Mock(return_value=client))
    build = Mock(side_effect=[bt.T.TopicError("offline"), bt.T.TopicResult("b", "skipped"),
                              bt.T.TopicError("offline"), bt.T.TopicResult("d", "skipped")])
    monkeypatch.setattr(bt.T, "build_topic", build)
    assert bt.main() == 1
    assert build.call_count == 3
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("state", ["stale", "missing", "invalid", "synced"])
def test_verify_requires_current_index_and_read_only_database(tmp_path, monkeypatch, state):
    verify = verify_deepread_batch
    nd = tmp_path / "notes #1"
    nd.mkdir()
    settings = SimpleNamespace(processing=SimpleNamespace(notes_dir=nd))
    monkeypatch.setattr(verify, "load_scholar_settings", Mock(return_value=settings))
    ledger = {"done": {"a": {"at": "20260102T000000"}}}
    index = {"generated_at": "2026-01-01" if state == "stale" else "2026-01-03",
             "papers": [{"citekey": "a", "reading_depth": "chunked"}]}
    (nd / verify.LEDGER_NAME).write_text(json.dumps(ledger))
    (nd / verify.INDEX_NAME).write_text(json.dumps(index))
    monkeypatch.setattr(embed_store, "chunks_from_index", lambda *args: [])
    db = nd / embed_store.DB_NAME
    if state in ("invalid", "synced"):
        con = sqlite3.connect(db)
        if state == "synced":
            con.execute("CREATE TABLE chunks(id TEXT)")
        con.close()
    opened = []
    real_connect = sqlite3.connect

    def open_db(*args, **kwargs):
        opened.append(real_connect(*args, **kwargs))
        return opened[-1]

    connect = Mock(side_effect=open_db)
    monkeypatch.setattr(sqlite3, "connect", connect)
    assert verify.main() == (0 if state == "synced" else 1)
    if state in ("invalid", "synced"):
        connect.assert_called_once_with(db.resolve().as_uri() + "?mode=ro", uri=True)
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            opened[0].execute("SELECT 1")
    else:
        connect.assert_not_called()
        assert not db.exists()


def test_ingest_opens_client_only_for_pdfs_and_reports_partial_failure(tmp_path, monkeypatch):
    args = SimpleNamespace(config="", month="2026-01", pdf=[tmp_path], recursive=False,
                           title="", force=False)
    settings = Mock()
    settings.processing.notes_dir = tmp_path
    monkeypatch.setattr(read_pdf, "_load_settings", lambda _: settings)
    factory = Mock()
    monkeypatch.setattr(read_pdf, "LLMClient", factory)
    assert read_pdf.cmd_ingest(args) == 2
    factory.assert_not_called()
    for name in ("a.pdf", "b.pdf"):
        (tmp_path / name).touch()
    done = {"title": "A", "bundle": "a.json", "pdf_path": "a.pdf", "skipped": "final"}
    ingest = Mock(side_effect=[done, ValueError("bad PDF")])
    monkeypatch.setattr(pdf_ingest, "ingest_pdf", ingest)
    assert read_pdf.cmd_ingest(args) == 1
    assert ingest.call_count == 2
    factory.return_value.close.assert_called_once_with()


@pytest.mark.parametrize("value", [True, False])
def test_month_collection_rejects_boolean_count(tmp_path, value):
    bundle = tmp_path / "a.paper.json"
    bundle.write_text(json.dumps({"status": "final", "close_reading_final": {"sections": []},
                                  "cross_check_report": {"verified_count": value}}))
    segments, skipped, broken, _ = read_pdf._collect_month_segments(tmp_path, ".paper.json")
    assert (segments, skipped, broken) == ([], [bundle.name], [])


def test_rebuild_reuses_embedding_client_and_closes_on_write_error(tmp_path, monkeypatch):
    embed = Mock()
    factory = Mock(return_value=embed)
    monkeypatch.setattr(read_pdf, "_passage_embed_fn", factory)
    monkeypatch.setattr(read_pdf, "_collect_month_segments", lambda *args: ([Mock()], [], [], {}))
    monkeypatch.setattr(read_pdf, "_bundle_inventory", Mock(side_effect=[{}, {"new": 1}, {}]))
    monkeypatch.setattr(read_pdf, "_RETRY_BACKOFF", 0)
    monkeypatch.setattr(read_pdf, "_reuse_citekeys", lambda *args: ({}, None))
    write = Mock(side_effect=[{"note_path": "note.md"}, OSError("disk full")])
    monkeypatch.setattr(notes, "write_notes", write)
    with pytest.raises(OSError, match="disk full"):
        read_pdf._rebuild_month(tmp_path, "2026-01", Mock())
    factory.assert_called_once()
    assert [call.kwargs["embed_fn"] for call in write.call_args_list] == [embed, embed]
    embed.close.assert_called_once_with()


@pytest.mark.parametrize("available", [True, False])
def test_passage_embedding_releases_client(monkeypatch, available):
    client = Mock()
    if not available:
        client.probe.side_effect = embeddings.EmbeddingError("offline")
    monkeypatch.setattr(embeddings, "EmbeddingClient", Mock(return_value=client))
    fn = embeddings.passage_embed_fn(SimpleNamespace(embedding_model="stub"))
    if available:
        fn(["a"], batch_size=1)
        client.embed.assert_called_once_with(["a"], batch_size=1)
        fn.close()
    else:
        assert fn is None
    client.close.assert_called_once_with()


def test_model_query_uses_repo_config_and_exits_on_error(tmp_path, monkeypatch):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = shutil.copy(SCRIPTS / "check_models.py", scripts)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/config.env").write_text("API__GEMINI_API_KEY=example")
    monkeypatch.chdir(scripts)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    genai = Mock()
    genai.Client.return_value.models.list.side_effect = RuntimeError("offline")
    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(genai=genai))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(script))
    assert exc.value.code == 1
    genai.Client.assert_called_once_with(api_key="example")


def test_passage_embed_partial_preserves_existing_model_cache(tmp_path, monkeypatch):
    import fitz
    from src.scholar import page_shots

    pdf = tmp_path / "paper.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((72, 72), "Sample evidence text")
        doc.save(pdf)
    fp, tag = page_shots.pdf_tag(pdf)
    ck = "chen2025"
    out_root = tmp_path / "_shots"
    cdir = out_root / ck
    cdir.mkdir(parents=True)
    sent = "Sample evidence text"
    sk = page_shots.sentence_key(sent)
    rel = f"{ck}/q_{tag}_{sk}.jpg"
    img = out_root / rel
    img.write_bytes(b"cached-jpg")
    (cdir / f"passages.{tag}.json").write_text(json.dumps({
        "pdf_fp": fp,
        "v": page_shots.PASSAGE_VERSION,
        "model": "bge-m3",
        "items": {sk: {"rel": rel, "page": 1, "printed": "1", "score": 0.9}},
        "hints": {sk: "1"},
    }), encoding="utf-8")

    client = Mock()
    client.model = "bge-m3"
    client.embed.side_effect = AssertionError("不应使已有 bge-m3 缓存失效重算")
    monkeypatch.setattr(embeddings, "EmbeddingClient", Mock(return_value=client))
    fn = embeddings.passage_embed_fn(SimpleNamespace(embedding_model="bge-m3"))
    try:
        hits = page_shots.passages_for_paper(pdf, ck, [{"text": sent, "page": "1"}], out_root, embed=fn)
    finally:
        fn.close()
    assert hits[sk]["rel"] == rel
    assert img.read_bytes() == b"cached-jpg"
    assert fn.model == "bge-m3"
