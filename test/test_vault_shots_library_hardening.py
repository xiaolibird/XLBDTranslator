"""文献笔记迁移、主题同步、共享截图与策展命令。"""
import json
import sys

import pytest

from scripts import build_vault, manage_library
from src.scholar import library_ops, page_shots, vault
from src.scholar.notes_index import INDEX_JSON


@pytest.fixture
def build_dirs(tmp_path, monkeypatch):
    dest = tmp_path / "vault"
    dest.mkdir()
    index = {"generated_at": "today", "papers": [{"citekey": "paper"}]}
    (tmp_path / INDEX_JSON).write_text(json.dumps(index))
    monkeypatch.setattr(sys, "argv", ["build_vault", "--notes-dir", str(tmp_path), "--vault-dir", str(dest)])
    monkeypatch.setattr(build_vault, "load_topic_specs", lambda path: [])
    return dest / vault.META_JSON


@pytest.mark.parametrize("stage", ["topics", "qa", "weekly"])
def test_failed_sync_preserves_source_stamps(build_dirs, monkeypatch, stage, caplog):
    build_dirs.write_text('{"source_index_generated_at":"yesterday"}')

    def fail(*args, **kwargs):
        raise RuntimeError("sync interrupted")

    monkeypatch.setattr(build_vault, f"sync_{stage}_to_vault", fail)
    assert build_vault.main() == 2
    assert "sync interrupted" in caplog.text
    assert json.loads(build_dirs.read_text()) == {"source_index_generated_at": "yesterday"}


def test_full_sync_writes_meta_once_after_weekly(build_dirs, tmp_path, monkeypatch):
    written = []
    write = vault.write_if_changed

    def record(path, content):
        if path == build_dirs:
            written.append(json.loads(content))
        return write(path, content)

    def weekly(*args, **kwargs):
        assert not written
        return {"conflicts": ["week"]}

    qa = tmp_path / "topics/qa/q.md"
    qa.parent.mkdir(parents=True)
    qa.write_text("question")
    monkeypatch.setattr(vault, "write_if_changed", record)
    monkeypatch.setattr(build_vault, "sync_qa_to_vault", lambda *a, **kw: {})
    monkeypatch.setattr(build_vault, "sync_weekly_to_vault", weekly)
    assert build_vault.main() == 1
    meta, = written
    assert meta["source_topics_mtime"] == qa.stat().st_mtime
    assert meta["conflicts"] == ["week"]
    assert "cleanup_skipped_due_to_limit" not in meta["counts"]


def test_topics_only_refreshes_counts_and_keeps_paper_conflicts(build_dirs, monkeypatch):
    build_dirs.write_text(json.dumps({"counts": {"new": 19}, "conflicts": ["paper", "resolved-topic"]}))
    sys.argv.append("--topics-only")
    for stage, n in (("topics", 3), ("qa", 2), ("weekly", 1)):
        monkeypatch.setattr(build_vault, f"sync_{stage}_to_vault",
                            lambda *args, n=n, **kwargs: {"synced": n})
    assert build_vault.main() == 1
    meta = json.loads(build_dirs.read_text())
    assert meta["counts"] == {"topics_synced": 3, "qa_synced": 2, "weekly_synced": 1}
    assert meta["conflicts"] == ["paper"]


def _old_note(dest, key, doi, zone=vault.DEFAULT_USER_ZONE):
    paper = {"citekey": key, "title": "Study", "doi": doi, "year": 2020}
    fm = vault.build_frontmatter(paper, preserved={"tags": ["复读"], "rating": 5})
    path = dest / vault.PAPERS_DIR / f"{key}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(vault.assemble(fm, "旧正文", zone))
    return path


@pytest.mark.parametrize("doi", ["10.1/X", None])
def test_renamed_paper_inherits_user_content(tmp_path, doi):
    dest = tmp_path / "vault"
    old = _old_note(dest, "old", doi, vault.DEFAULT_USER_ZONE + "复核附表")
    entry = {"citekey": "new", "title": "Revised" if doi else "Study", "year": 2024,
             "doi": doi.lower() if doi else None, "has_full_text_reading": True}
    new = old.with_name("new.md")
    index = {"papers": [entry]}
    preview = vault.write_vault(index, tmp_path, dest, dry_run=True)
    assert old.exists() and not new.exists()
    report = vault.write_vault(index, tmp_path, dest)
    assert preview["merged"] == report["merged"] == 1
    assert not old.exists() and not report["orphan_papers"]
    fm, body = vault.split_frontmatter(new.read_text())
    assert fm["citekey"] == "new" and fm["rating"] == 5 and "复读" in fm["tags"]
    assert fm["year"] == 2024 and "年份/2020" not in fm["tags"]
    assert "复核附表" in vault.extract_user_zone(body) and "旧正文" not in body


@pytest.mark.parametrize("old_dois", [[None, None], ["10.1/x", "10.1/x"], ["10.1/other"]])
def test_ambiguous_or_incompatible_orphans_keep_custom_properties(tmp_path, old_dois):
    dest = tmp_path / "vault"
    old = [_old_note(dest, f"old{i}", doi) for i, doi in enumerate(old_dois)]
    entry = {"citekey": "new", "title": "Study", "doi": "10.1/x" if old_dois[0] else None}
    report = vault.write_vault({"papers": [entry]}, tmp_path, dest, include_maybe=True)
    assert report["orphan_papers"] == [p.stem for p in old]
    assert all(p.exists() for p in old)
    fm, _ = vault.split_frontmatter(old[0].with_name("new.md").read_text())
    assert "rating" not in fm and "复读" not in fm["tags"]


def test_limited_build_renames_only_the_selected_paper(tmp_path):
    dest = tmp_path / "vault"
    old = _old_note(dest, "old", "10.1/x")
    other = _old_note(dest, "other", "10.1/y")
    before = other.read_bytes()
    index = {"papers": [{"citekey": "new", "doi": "10.1/x"},
                        {"citekey": "other", "doi": "10.1/y"}]}
    report = vault.write_vault(index, tmp_path, dest, include_maybe=True, limit=1)
    assert report["merged"] == 1 and not report["pruned"]
    assert not old.exists() and other.read_bytes() == before
    assert "rating: 5" in old.with_name("new.md").read_text()


def test_rename_keeps_source_on_write_error(tmp_path, monkeypatch):
    dest = tmp_path / "vault"
    old = _old_note(dest, "old", None, vault.DEFAULT_USER_ZONE + "保留批注")

    def fail(path, content):
        raise OSError("disk full")

    monkeypatch.setattr(vault, "write_if_changed", fail)
    with pytest.raises(OSError, match="disk full"):
        vault.write_vault({"papers": [{"citekey": "new", "title": "Study"}]}, tmp_path, dest,
                          include_maybe=True)
    assert "保留批注" in old.read_text()


@pytest.mark.parametrize("change", ["version", "page_map"])
def test_passage_cleanup_only_removes_current_misses(tmp_path, monkeypatch, change):
    fitz = pytest.importorskip("fitz")
    pdf = tmp_path / "paper.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(pdf)
    sentences = [{"text": t} for t in ("其他札记", "本次未命中", "本次重绘")]
    hit = {"page": 1, "rect": (20, 30, 90, 60), "score": 1.0}
    monkeypatch.setattr(page_shots, "locate_passages", lambda *a, **kw: [hit] * 3)
    pm = page_shots.PageMap(1)
    crops = page_shots.passages_for_paper(pdf, "key", sentences, tmp_path, object(), page_map=pm)
    other, missed, refreshed = [tmp_path / crops[page_shots.sentence_key(s["text"])]["rel"]
                                for s in sentences]
    if change == "version":
        monkeypatch.setattr(page_shots, "PASSAGE_VERSION", "next")
    else:
        pm = page_shots.PageMap(1, offset=1)
    monkeypatch.setattr(page_shots, "locate_passages", lambda *a, **kw: [None, hit])
    page_shots.passages_for_paper(pdf, "key", sentences[1:], tmp_path, object(), page_map=pm)
    assert other.exists() and not missed.exists() and refreshed.exists()


@pytest.mark.parametrize("args", [
    ["status", "valid", "unknown", "--set", "muted"],
    ["tag", "valid", "unknown", "--add", "read"],
    ["tag", "unknown", "--remove", "read"],
    ["project", "valid", "duplicate", "Study"],
    ["note", "MISSING-KEY-1", "memo"],
])
def test_library_rejects_non_keeper_batch_before_writing(tmp_path, capsys, args):
    index = {"papers": [{"citekey": "valid"}, {"citekey": "duplicate", "duplicate_of": "valid"},
                        {"citekey": "MISSING-KEY-1"}]}
    (tmp_path / INDEX_JSON).write_text(json.dumps(index))
    assert manage_library.main(["--notes-dir", str(tmp_path), *args]) == 2
    assert "citekey" in capsys.readouterr().err
    assert not library_ops.meta_path(tmp_path).exists()
