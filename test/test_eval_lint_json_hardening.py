"""筛选评测、札记检查和模型响应的离线测试。"""
import json
import runpy
import sqlite3
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import entail_audit as entail, filter_eval as cli, lint_notes
from src.scholar import embed_store, filter_eval as fe, lint, lint_freshness as freshness
from src.scholar.workflow import ScholarWorkflow
from src.utils.json_tools import _SALVAGE_MAX_CHARS, loads_lenient, looks_like_complete_json


def _entries(items, *runs):
    return fe.build_entries(items, [
        [dict(item_id=it["item_id"], verdict=v, confidence=0.9, provider="p",
              served_model="m", fell_back=False) for it, v in zip(items, run)]
        for run in runs])


def test_stream_population_requires_unchanged_samples_per_group():
    def label(key, source, action, prod):
        return dict(dedup_key=key, user_decision_source=source, user_decision=action,
                    filter_decision=prod, confirmed_at="2026-01-02T00:00:00")

    rows = [label("a", "user", "keep", "EXCLUDE"), label("b", "user", "drop", "MAYBE"),
            label("c", "default_accepted", "drop", "EXCLUDE"),
            label("d", "auto_agent", "keep", "INCLUDE")]
    items, stats = fe.stream_gold_items(rows)
    assert stats["n_default_accepted"] == 1 and len(items) == 2
    sm = fe.compute_metrics(_entries(items, ["INCLUDE"] * 2, ["EXCLUDE"] * 2))["s_stream"]
    assert sm["prod_miss"]["p"] is sm["prod_miss"]["weighted"] is None
    assert sm["prod_false_keep"]["p"] is None and "N/A" in fe._fmt_rate(sm["prod_miss"])
    assert sm["now_keep_pos"]["p"] == 0 and sm["now_false_include"]["p"] == 1

    items, _ = fe.stream_gold_items(rows, include_default_accepted=True)
    assert {it["dedup_key"] for it in items} == {"a", "b", "c"}
    sm = fe.compute_metrics(_entries(items, ["MAYBE"] * 3))["s_stream"]
    assert sm["prod_miss"]["weighted"] == 0.5 and sm["prod_false_keep"]["p"] is None


def test_negative_items_count_any_false_positive():
    items = [dict(item_id=str(i), stratum="H-stream", label="negative") for i in range(3)]
    m = fe.compute_metrics(_entries(items, ["EXCLUDE", "MAYBE", "FALLBACK"],
                                    ["INCLUDE", "EXCLUDE", "EXCLUDE"]))
    assert m["h_false_keep"]["k"] == 2 and m["h_false_include"]["k"] == 1


def test_paired_fallback_is_a_drop_in_both_directions():
    def run(*vs):
        return {"entries": [dict(item_id=i, title=str(i), worst=v) for i, v in enumerate(vs)]}

    result = fe.paired_between_runs(run("MAYBE", "EXCLUDE", "FALLBACK", "FALLBACK"),
                                    run("FALLBACK", "FALLBACK", "INCLUDE", "EXCLUDE"))
    assert result["keep_base"] == result["keep_new"] == 0.25
    assert result["lost"] == result["gained"] == 1
    assert result["lost_items"] == [{"item_id": 0, "title": "0"}]


def test_blind_sheet_survives_pool_removal_and_run_counts_all_batches(tmp_path, monkeypatch):
    edir = fe.eval_dir(tmp_path)
    edir.mkdir(parents=True)
    (tmp_path / "literature_index.json").write_text('{"papers":[]}')
    fe.registry_paths(edir, 1)["state"].write_text('{"batches_registered_at":"2025-01-01"}')
    sample = dict(item_id=fe.item_id_of("k"), dedup_key="k", pool="EXCLUDE", verdict="EXCLUDE",
                  weight=7, conf_bin="0.9", title="原题", abstract="第一行\n第二行")
    rows, key = fe.label_sheet_rows([sample])
    rows[0]["label"] = "应收"
    fe.write_label_sheet(edir / "label_sheet_day.csv", rows)
    (edir / "label_key_day.json").write_text(json.dumps({"key": key, "plan": {}}))
    args = ["--notes-dir", str(tmp_path), "--digest-dir", str(tmp_path),
            "--bib-arxiv", str(tmp_path / "a"), "--bib-ieee", str(tmp_path / "b")]
    assert cli.main(args + ["label-import", "--date", "day"]) == 0
    assert cli.main(args + ["build-gold"]) == 0
    (it,), _, _ = fe.load_gold(edir, 1)
    assert (it["title"], it["abstract"]) == ("原题", rows[0]["abstract"])
    assert it["dedup_key"] == "k" and it["sample"]["weight"] == 7

    wf = Mock()
    wf._get_filter_prompt_version.return_value = "filter-v3"
    wf._filter_by_llm.side_effect = lambda segs: wf._filter_served_models.update({"p:m": 1})
    monkeypatch.setattr("src.scholar.workflow.ScholarWorkflow", lambda settings: wf)
    assert cli.main(args + ["run", "--config", str(tmp_path / "missing.env"), "--repeats", "2"]) == 0
    assert cli._load_run(edir, None)["llm_batches_ok"] == 2


@pytest.mark.parametrize("model", ["other", "bge-m3"])
def test_rejected_vector_store_is_not_reused(tmp_path, monkeypatch, model):
    store = Mock(model=model)
    store.freshness_warning.return_value = "stale"
    store.freshness_lag_seconds.return_value = embed_store.STALE_DEGRADE_SECONDS + 1
    load = Mock(return_value=store)
    monkeypatch.setattr(embed_store.VectorStore, "load", load)
    wf = ScholarWorkflow.__new__(ScholarWorkflow)
    wf.settings = SimpleNamespace(processing=SimpleNamespace(notes_dir=tmp_path),
                                  llm=SimpleNamespace(embedding_model="bge-m3"))
    wf._vector_store = None
    wf._filter_by_llm = wf._library_neighbors
    reps = fe.run_eval(wf, [dict(item_id="1", title="t")], repeats=2)
    assert all(rep[0]["rag_degraded"] for rep in reps)
    assert wf._vector_store is None and load.call_count == 2


def _pair(i):
    return lint.CandidatePair(f"P{i}", 0.9, lint.PairSide("a", f"甲{i}"), lint.PairSide("b", "乙"))


@pytest.mark.parametrize("size", [0, -1])
def test_lint_rejects_invalid_batch_size(monkeypatch, size):
    monkeypatch.setattr(sys, "argv", ["lint_notes", "--batch-size", str(size)])
    assert lint_notes.main() == 2
    with pytest.raises(ValueError):
        lint.adjudicate_contradictions(None, [_pair(1)], "", batch_size=size)


def test_contradictions_count_only_expected_refs_and_stop_after_empty_batches():
    llm = Mock()
    llm.call.return_value = '{"verdicts":[{"pair":"P1","relation":"none"}]}'
    vs, rep = lint.adjudicate_contradictions(llm, [_pair(i) for i in range(1, 8)], "", batch_size=2)
    assert llm.call.call_count == 3 and rep.batches_failed == 3
    assert len(vs) == 1 and rep.missing == 6 and rep.invalid_refs == 2
    assert "P2" in rep.errors[0]


def test_failed_contradictions_keep_previous_findings_date_and_reminder(tmp_path, monkeypatch):
    topics = tmp_path / "topics"
    topics.mkdir()
    (tmp_path / "literature_index.json").write_text('{"papers":[{"citekey":"a"}]}')
    cfg = tmp_path / "test.env"
    cfg.write_text(f"PROCESSING__NOTES_DIR={tmp_path}\n")
    pair = _pair(1)
    before = datetime(2024, 1, 1)
    old = lint.render_lint_report(
        verdicts=[lint.Verdict(pair, "conflict", note="旧结论")], candidates=[pair],
        verdict_report=lint.VerdictReport(judged=1), retraction=lint.RetractionScan(),
        stale_claims=[], coverage=lint.CoverageReport(), now=before, acks={pair.pid: "已读"})
    lint.write_lint_report(topics, old, lint.LintCounts(contradictions=1), now=before)
    monkeypatch.setattr(sys, "argv", ["lint_notes", "--offline", "--skip-stale", "--skip-coverage",
                                     "--skip-freshness", "--config", str(cfg)])
    monkeypatch.setattr(lint_notes.VectorStore, "load", Mock(return_value=Mock()))
    monkeypatch.setattr(lint, "find_contradiction_candidates", Mock(return_value=[pair]))
    llm = Mock()
    llm.call.return_value = '{"verdicts":[]}'
    monkeypatch.setattr(lint_notes, "LLMClient", lambda settings: llm)
    assert lint_notes.main() == 2
    stamp, body = lint.read_previous_lint(topics)["contradictions"]
    assert stamp == before.isoformat() and "本轮对撞失败" in body and "旧结论" in body
    assert "主视野没有待办" not in body and "都是你此前确认过的" not in body
    assert lint.read_previous_lint_counts(topics)["n_contradictions"] == 1
    assert "距上次跨文献对撞已" in (topics / "_lint.md").read_text()


def test_lint_cli_reports_unhandled_failure(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["lint_notes"])
    monkeypatch.setattr("src.scholar.settings.load_scholar_settings", Mock(side_effect=ValueError("坏配置")))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(lint_notes.__file__, run_name="__main__")
    assert exc.value.code == 2 and "坏配置" in capsys.readouterr().err


def test_lint_failure_without_retraction_hit():
    result = lint.summarize_lint_run("", "ValueError", 1)
    assert not result.ok and not result.alert and "撤稿" not in result.detail
    assert "ValueError" in result.detail


def test_store_uri_and_missing_topic_source(tmp_path):
    db = tmp_path / "notes#1.sqlite"
    con = sqlite3.connect(db)
    try:
        con.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        con.execute("INSERT INTO meta VALUES ('built_at', 'today')")
        con.commit()
    finally:
        con.close()
    assert freshness.read_store_meta(db) == ({"built_at": "today"}, "")
    assert not (tmp_path / "notes").exists()
    idx = tmp_path / "literature_index.json"
    idx.write_text('{"generated_at":"2025-01-01T12:00:00","papers":[]}')
    (tmp_path / "_meta.json").write_text(
        '{"source_index_generated_at":"2025-01-01T12:00:00","source_topics_mtime":123}')
    report = freshness.check_freshness(idx, tmp_path, tmp_path, None, None)
    vault = next(item for item in report.items if item.key == "vault")
    assert vault.state == freshness.PENDING and "缺失" in vault.detail


def test_quote_must_be_contained_in_one_source():
    quotes = ["第一项结果", "第二项结果"]
    assert not entail._verify_quote("第一项结果第二项结果", quotes)
    assert entail._verify_quote("第二项结果属实", ["无", "文中第二项结果属实"])


def test_empty_entailment_batches_trip_breaker_and_close_client(tmp_path, monkeypatch):
    items = [entail.Item(f"C{i}", "p", "s", "claim") for i in range(4)]
    monkeypatch.setattr(sys, "argv", ["entail", "--topics-dir", str(tmp_path), "--limit", "4",
                                     "--batch-size", "1", "--json"])
    monkeypatch.setattr(entail, "iter_pages", Mock(return_value=["p"]))
    monkeypatch.setattr(entail, "collect_items", Mock(return_value=items))
    monkeypatch.setattr(entail, "load_scholar_settings", Mock(return_value=Mock()))
    llm = Mock()
    llm.call.return_value = '{"verdicts":[{"id":"C99","verdict":"supported"}]}'
    monkeypatch.setattr(entail, "LLMClient", lambda settings: llm)
    assert entail.main() == 1
    assert llm.call.call_count == 2
    llm.close.assert_called_once()


def test_only_strict_json_may_exceed_salvage_limit():
    payload = '[{"id":1},{"text":"' + "x" * _SALVAGE_MAX_CHARS
    assert loads_lenient(payload) is None
    assert loads_lenient(payload + '"}]')[0] == {"id": 1}


def test_json_boundaries_distinguish_examples_and_ambiguous_results():
    example = json.dumps([{"decision": "EXCLUDE", "text": "[}]" * 30}])
    actual = '{"verdicts":[{"decision":"INCLUDE"}]}'
    assert loads_lenient(f"示例：{example}\n实际裁决：{actual}\n完毕") == json.loads(actual)
    for text in [example + actual, '结果：' + example + ' 或 ' + actual + '。', '{"a":1}\n{"b":2}']:
        assert loads_lenient(text) is None and not looks_like_complete_json(text)


@pytest.mark.parametrize("text,expected", [
    ('[{"id":1,"decision":"INCLUDE"}]\n注：见 [1]。', [{"id": 1, "decision": "INCLUDE"}]),
    ('{"verdicts":[{"decision":"INCLUDE"}]}\n说明：{无}', {"verdicts": [{"decision": "INCLUDE"}]}),
])
def test_json_trailing_prose_brackets_do_not_invalidate_payload(text, expected):
    assert loads_lenient(text) == expected
    assert looks_like_complete_json(text)
