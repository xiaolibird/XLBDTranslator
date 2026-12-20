"""确认、入库与研究画像的跨模块行为。"""
import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import auto_triage, confirm_ingest, ingest_notes, manage_profile, profile_drift
from src.scholar import confirm as C, coverage, filter_eval, notes_index, research_profile
from src.scholar import profile_drift as drift
from src.scholar.schema import DigestOutput, PaperMetadata, PaperSegment
from src.utils.osa_dialog import AskResult, ChooseResult

NOW = datetime(2026, 11, 2, 10)
DAY = NOW.date().isoformat()
RUN = "digest_20261102_090000"


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def queue(notes, *keys, day=DAY, state="pending"):
    qp = C.queue_path(notes, day)
    items = [dict(dedup_key=k, paper_id=k, run_id=RUN, title="Paper " + k, category="include",
                  source="digest", default_checked=True, state=state) for k in keys]
    write_json(qp, dict(run_date=day, items=items, runs={}))
    return qp


def make_digest(root, run=RUN, kind="rolling"):
    segs = [PaperSegment(segment_id=i, paper_id=str(i), original_abstract="abstract " + str(i),
                         metadata=PaperMetadata(paper_id=str(i), title="Study " + str(i))) for i in (1, 2)]
    root.mkdir(exist_ok=True)
    digest = DigestOutput(digest_id=run, title="Digest", description="Test", segments=[],
                          undecided_segments=segs)
    digest.save_to_file(root / (run + ".json"))
    write_json(root / (run + "_stats.json"), {"run_kind": kind})
    return digest


def test_undecided_keeps_rebuilt_by_run_and_missing_record_retried(tmp_path):
    dig = tmp_path / "digest"
    d = make_digest(dig)
    make_digest(dig, "digest_20261102_090001")
    C.sync_queue(tmp_path, dig)
    rows = C.pending_items(tmp_path)
    C.record_decisions(tmp_path, [(p, it["dedup_key"], "keep") for p, it in rows])
    qp = rows[0][0]
    q = C.load_queue(qp)
    q["items"][0]["source"] = "digest"
    write_json(qp, q)
    d.undecided_segments.pop()
    d.save_to_file(dig / (RUN + ".json"))
    gate = C.gate_segments([], tmp_path, dig, None, None)
    assert gate.n_confirmed == 2 and gate.n_rebuild_failed == 1
    assert len(gate.segs) == 1 and gate.segs[0].original_abstract == "abstract 1"
    assert gate.segs[0].filter_decision.stage == "manual_pick"
    write_json(tmp_path / notes_index.INDEX_JSON, {"papers": [
        {"dedup_key": "doi:10.2/abc", "title": "STUDY — 1."}]})
    confirm_ingest.ingest_confirmed(tmp_path, [DAY], notify=None, runner=lambda argv: 1)
    first, second = C.load_queue(rows[0][0])["items"]
    assert first["ingested_at"] and not second["ingested_at"]
    assert second["ingest_attempts"] == 1


def test_direct_ingest_marks_only_picked_before_doi_enrichment(tmp_path, monkeypatch):
    dig = tmp_path / "digest"
    make_digest(dig)
    C.sync_queue(tmp_path, dig)
    C.record_decisions(tmp_path, [(p, it["dedup_key"], "keep") for p, it in C.pending_items(tmp_path)])

    def ingest(segs, *args, **kwargs):
        assert len(segs) == 1
        segs[0].metadata.doi = "10.2/new"
        return dict(status="ok", count=1, md="paper.md", full_text=0, citekey=1)

    monkeypatch.setattr(ingest_notes.ing, "run_ingest", ingest)
    monkeypatch.setattr(ingest_notes, "load_scholar_settings",
                        lambda *a, **kw: SimpleNamespace(processing=SimpleNamespace(notes_dir=tmp_path)))
    monkeypatch.delenv("SCHOLAR_NO_CONFIRM", raising=False)
    monkeypatch.setattr(sys, "argv", ["ingest", "--week", DAY, "--digest-dir", str(dig),
                                      "--no-index", "--pick", "1"])
    assert ingest_notes.main() == 0
    first, second = C.load_queue(C.queue_path(tmp_path, DAY))["items"]
    assert first["ingested_at"] and not second["ingested_at"]


def test_sync_skips_monthly_runs(tmp_path):
    make_digest(tmp_path, kind="date_range")
    assert C.sync_queue(tmp_path, tmp_path).runs_new == 0
    assert not C.list_queues(tmp_path)


@pytest.mark.parametrize("bad", ["{", "[]", "{}"])
def test_broken_queue_kept_and_reported_with_date(tmp_path, capsys, bad):
    make_digest(tmp_path)
    qp = queue(tmp_path, "a")
    qp.write_text(bad)
    args = ["--notes-dir", str(tmp_path), "--digest-dir", str(tmp_path), "--date", DAY]
    assert confirm_ingest.main(args, dialogs=object()) == 1
    assert RUN in capsys.readouterr().err
    assert auto_triage.main(args, llm=object(), notify=lambda *a: None) == 1
    assert RUN in capsys.readouterr().err
    assert qp.read_text() == bad


def test_multi_queue_write_failure_restores_queues_and_label_offset(tmp_path, monkeypatch):
    one = queue(tmp_path, "a")
    two = queue(tmp_path, "b", day="2026-11-03")
    labels = C.labels_path(tmp_path)
    labels.parent.mkdir(parents=True)
    labels.write_text('{"title":"保留"}\n')
    before = [p.read_bytes() for p in (one, two, labels)]
    replace = Path.replace

    def fail_second(path, dest):
        if dest == two:
            raise OSError("写入失败")
        return replace(path, dest)

    monkeypatch.setattr(Path, "replace", fail_second)
    with pytest.raises(OSError, match="写入失败"):
        C.record_decisions(tmp_path, [(one, "a", "keep"), (two, "b", "drop")])
    assert [p.read_bytes() for p in (one, two, labels)] == before


def test_session_excludes_other_decisions_and_preserves_other_drafts(tmp_path):
    qp = queue(tmp_path, "a", "b")
    queue(tmp_path, "c", day="2026-11-03")
    C._save_draft(tmp_path, {"c": False}, NOW)

    def ask(message, buttons, *args, **kwargs):
        if C.BTN_COMMIT in buttons:
            assert C._load_draft(tmp_path) == {"a": True, "b": False, "c": False}
            C.record_decisions(tmp_path, [(qp, "a", "drop")])
        return AskResult("ok", buttons[-1], False)

    dialogs = SimpleNamespace(ask=ask, choose=lambda items, *a, **kw: ChooseResult("ok", items[:1]))
    result = C.run_session(tmp_path, dialogs, require_gui=False, now=NOW, run_dates={DAY})
    assert result.n_keep == 0 and result.n_drop == result.n_removed == 1
    assert not result.keep_run_dates and "冲突" in result.reason
    assert C._load_draft(tmp_path) == {"c": False}


def test_auto_triage_conflict_and_same_day_reports(tmp_path, capsys):
    qp = queue(tmp_path, "first")
    args = ["--date", DAY, "--digest-dir", str(tmp_path), "--notes-dir", str(tmp_path)]

    def decide(prompt):
        C.record_decisions(tmp_path, [(qp, "first", "drop")])
        return json.dumps({"verdicts": [{"id": "first", "verdict": "keep"}]})

    def run(call):
        assert auto_triage.main(args, llm=object(), call=call, notify=lambda *a: None, now=NOW,
                                runner=lambda argv: pytest.fail("没有提交保留项")) == 0

    run(decide)
    assert "冲突" in capsys.readouterr().err
    queue(tmp_path, "second")
    run(lambda prompt: json.dumps({"verdicts": [{"id": "second", "verdict": "drop"}]}))
    report = next(C.pending_dir(tmp_path).glob("auto_triage_*.md")).read_text()
    assert "冲突" in report and "Paper first" not in report and "Paper second" in report


def test_reopen_checks_lock_and_index_identity(tmp_path):
    qp = queue(tmp_path, "arxiv:123", state="keep")
    with ingest_notes._acquire_ingest_lock(tmp_path):
        assert C.reopen_run(tmp_path, DAY)[0] == "busy"
    write_json(tmp_path / notes_index.INDEX_JSON,
               {"papers": [{"dedup_key": "doi:10.1/x", "arxiv_id": "arXiv:123"}]})
    assert C.reopen_run(tmp_path, DAY) == ("ingested", 1)
    assert C.load_queue(qp)["items"][0]["state"] == "keep"


def test_stream_as_of_before_retraction_and_drift_sources(tmp_path):
    row = dict(confirmed_at=NOW.isoformat(), dedup_key="a", filter_decision="INCLUDE",
               user_decision="drop", filter_bucket=["A", "A", "B"])
    path = C.labels_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(row) + "\n" + json.dumps(dict(
        row, user_decision="retracted", confirmed_at="2026-11-03T09:00:00")))
    assert C.load_stream_labels(tmp_path, as_of=DAY) == [row]
    assert C.load_stream_labels(tmp_path, as_of=NOW, since=NOW) == [row]
    assert not C.load_stream_labels(tmp_path)
    rows = [dict(row, user_decision_source=s) for s in ("auto_agent", "default_accepted", "user")]
    a = drift.analyze(rows, now=NOW, min_cluster=1, include_default_accepted=True)
    assert a.n_labels == a.n_removed == 2
    assert [(c.key, c.n, c.share) for c in a.clusters] == [("A", 2, 1), ("B", 2, 1)]


def test_drift_closes_owned_client_on_failure(tmp_path, monkeypatch):
    closed = []
    client = SimpleNamespace(close=lambda: closed.append(True), embed=lambda xs: [])
    monkeypatch.setattr(profile_drift, "default_embed_client", lambda config: client)
    monkeypatch.setattr(C, "load_stream_labels", lambda notes, as_of: [{}] if as_of == NOW else [])

    def fail(*args, **kwargs):
        raise RuntimeError("分析失败")

    monkeypatch.setattr(drift, "analyze", fail)
    for embed in (None, client.embed):
        with pytest.raises(RuntimeError, match="分析失败"):
            profile_drift.main(["--notes-dir", str(tmp_path)], now=NOW, embed_fn=embed)
    assert closed == [True]


@pytest.mark.parametrize("bad", ["bad: [", "[]", "bucket_labels: []", "interests: 42"])
def test_validate_and_use_read_inherited_yaml_uncached(tmp_path, monkeypatch, bad):
    rp = research_profile
    monkeypatch.setattr(rp, "PROFILE_FILE", tmp_path / "default.yaml")
    monkeypatch.setattr(rp, "PROFILES_DIR", tmp_path)
    monkeypatch.setattr(rp, "ACTIVE_PROFILE_FILE", tmp_path / "active")
    rp.PROFILE_FILE.write_text("{}")
    (tmp_path / "child.yaml").write_text("interests: Test")
    assert rp.get_profile(name="child")["interests"] == "Test"
    rp.PROFILE_FILE.write_text(bad)
    for command in ("validate", "use"):
        for name in ("default", "child"):
            assert manage_profile.main([command, name]) == 1
    assert not rp.ACTIVE_PROFILE_FILE.exists()


def test_copy_standalone_profile_retains_domain_isolation(tmp_path, monkeypatch):
    rp = research_profile
    monkeypatch.setattr(rp, "PROFILES_DIR", tmp_path)
    monkeypatch.setattr(rp, "PROFILE_FILE", tmp_path / "missing.yaml")
    (tmp_path / "parent.yaml").write_text("standalone: true\ninterests: Test")
    (tmp_path / "overlay.yaml").write_text("extends: parent")
    assert manage_profile.main(["create", "child", "--from", "overlay"]) == 0
    prof = rp.get_profile(name="child")
    assert prof["standalone"] and "未额外指定领域示例" in rp.get_few_shot_examples_text(profile=prof)


def test_coverage_books_placeholders_and_evaluation_records(tmp_path):
    index = {"papers": [
        dict(citekey="book", series="book", entry_type="book"),
        dict(citekey="ch1", series="book", entry_type="chapter", book_key="collection"),
        dict(citekey="ch2", series="book", entry_type="chapter", book_key="collection"),
        dict(citekey="MISSING-KEY-1"), dict(citekey="unknown", citekey_source="missing")]}
    fp = "filter-v3@x"
    directory = filter_eval.eval_dir(tmp_path)
    write_json(directory / "runs/run_a.json", dict(status="complete", config=dict(prompt_fingerprint=fp)))
    ctx = coverage.build_context(index, current_filter_fingerprint=fp, filter_eval_dir=directory)
    assert ctx.stats.library_keepers == 3 and len(ctx.abstract_only) == 3
    profile = coverage.page_evidence_profile([
        SimpleNamespace(citekey=key, ref=key) for key in ("MISSING-KEY-1", "unknown", "book")], ctx)
    assert profile.n_independent == 1
    block = "\n".join(coverage.render_coverage_block(ctx, profile, kind="qa"))
    assert "书籍 2 本（整本 1 条、章节 2 条）" in block and "已有完整评测记录" in block
    assert "认证" not in block
    other = coverage.coverage_stats(index, current_filter_fingerprint="other", filter_eval_dir=directory)
    assert other.filter_evaluated is False
