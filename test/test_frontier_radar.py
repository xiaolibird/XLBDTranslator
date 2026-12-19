# -*- coding: utf-8 -*-
"""医学顶刊与医学信息学前沿雷达及 Step 2.3 集成测试（全离线）。"""
import argparse
from datetime import date, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from src.scholar import cli as CLI
from src.scholar import frontier_radar as FR
from src.scholar.paths import repo_path
from src.scholar.schema import DigestOutput, ScholarSettings
from src.scholar import workflow as W
import scripts.frontier_radar as FR_CLI


def _paper(title, *, family="NEJM", journal="NEJM", mesh=None, concepts=None, pub_types=None, doi=None):
    return {
        "title": title,
        "journal_family": family,
        "watch_journal": journal,
        "journal": journal,
        "mesh_terms": list(mesh or []),
        "concepts": list(concepts or []),
        "pub_types": list(pub_types or []),
        "doi": doi,
        "published": "2026-02-15",
        "source": "pubmed",
    }


def test_load_watch_config_has_big4_groups():
    cfg = FR.load_watch_config()
    groups = {g["group"]: g for g in FR.list_watch_groups(cfg)}
    assert "big4_flagship" in groups
    assert groups["big4_flagship"]["count"] == 4
    assert "big4_ai_digital" in groups
    journals = FR.select_journals(cfg, groups=["big4_flagship"])
    assert {j["family"] for j in journals} == {"NEJM", "Lancet", "JAMA", "BMJ"}


def test_extract_and_compute_frontier_report_ranks_cross_journal_consensus():
    recent = [
        _paper("Trial 1", family="NEJM", journal="NEJM", mesh=["Humans", "Clinical Trial Protocols", "Large Language Models"], doi="10.1/a1"),
        _paper("Trial 2", family="Lancet", journal="Lancet", mesh=["Large Language Models"], doi="10.1/a2"),
        _paper("Trial 3", family="JAMA", journal="JAMA", concepts=["Large Language Models"], doi="10.1/a3"),
        _paper("Editorial on safety", family="BMJ", journal="BMJ", mesh=["Patient Safety"], is_comm=True) if False else {
            **_paper("Editorial on safety", family="BMJ", journal="BMJ", mesh=["Patient Safety"], doi="10.1/b1"),
            "is_commentary": True,
        },
        _paper("Patient safety study", family="BMJ", journal="BMJ", mesh=["Patient Safety"], doi="10.1/b2"),
    ]
    baseline = [
        _paper("Old safety 1", family="BMJ", journal="BMJ", mesh=["Patient Safety"], doi="10.1/o1"),
        _paper("Old safety 2", family="Lancet", journal="Lancet", mesh=["Patient Safety"], doi="10.1/o2"),
    ]
    cfg = FR.load_watch_config()
    rep = FR.compute_frontier_report(
        recent,
        baseline_papers=baseline,
        stopwords=cfg.get("generic_mesh_stopwords"),
        date_range=(date(2026, 1, 1), date(2026, 3, 1)),
        baseline_days=180,
    )
    assert rep["total_papers"] == 5
    assert rep["commentary_papers"] == 1
    assert rep["research_papers"] == 4

    hot = rep["hot_concepts"]
    assert hot[0]["concept"].lower() == "large language models"
    assert hot[0]["cross_family_score"] == 3
    assert hot[0]["growth_ratio"] > 1.0
    assert "Humans" not in {c["concept"] for c in hot}

    md = FR.render_radar_markdown(rep)
    assert "跨刊共识主题" in md
    assert "Large Language Models" in md


def test_title_ngram_fallback_for_ahead_of_print_papers():
    papers = [
        _paper("Digital twin simulation for acute sepsis triage", family="NEJM", doi="10.1/t1"),
        _paper("Digital twin modeling in intensive care unit", family="Lancet", doi="10.1/t2"),
    ]
    cmap = FR.extract_concepts(papers, include_title_phrases=True)
    assert "digital twin" in cmap
    assert len(cmap["digital twin"]["papers"]) == 2


def test_cli_list_and_json_mocked(monkeypatch, capsys):
    assert FR_CLI.main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "big4_flagship" in out

    monkeypatch.setattr(
        FR,
        "fetch_journal_papers",
        lambda *a, **kw: [
            _paper("Ambient AI scribing trial", family="NEJM", concepts=["Ambient AI"], doi="10.1/x1"),
            _paper("Ambient AI evaluation", family="JAMA", concepts=["Ambient AI"], doi="10.1/x2"),
        ],
    )
    assert FR_CLI.main(["--group", "big4_flagship", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total_papers"] == 2
    assert data["hot_concepts"][0]["concept"] == "Ambient AI"


def test_med_informatics_top20_group_dedup_and_venue_sync():
    cfg = FR.load_watch_config()
    groups = {g["group"]: g for g in FR.list_watch_groups(cfg)}
    assert "med_informatics_top20" in groups
    assert groups["med_informatics_top20"]["count"] == 20

    medinfo_journals = FR.select_journals(cfg, groups=["med_informatics_top20"])
    assert len(medinfo_journals) == 20
    names = {j["name"] for j in medinfo_journals}
    for expected in (
        "IEEE Journal of Biomedical and Health Informatics",
        "Journal of the American Medical Informatics Association",
        "npj Digital Medicine",
        "Journal of Medical Internet Research",
        "Artificial Intelligence in Medicine",
        "Computer Methods and Programs in Biomedicine",
    ):
        assert expected in names

    # 与 big4_ai_digital 合并应自动去重（共有 npj Digital Medicine / Lancet Digital Health / NEJM AI / BMJ Health & Care Informatics 4 刊）
    ai_journals = FR.select_journals(cfg, groups=["big4_ai_digital"])
    combined = FR.select_journals(cfg, groups=["big4_ai_digital", "med_informatics_top20"])
    assert len(ai_journals) == 6
    assert len(combined) == 22
    assert len({j["name"].lower() for j in combined}) == len(combined)

    # 校验 config/venue_lists.yaml 无重复 YAML 键，且 20 刊全部 ISSN 均在 white.issn 中
    class _NoDupLoader(yaml.SafeLoader):
        pass

    def _construct_mapping(loader, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            assert key not in mapping, f"发现重复 YAML 键: {key!r}"
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _NoDupLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)
    venue_data = yaml.load(repo_path("config/venue_lists.yaml").read_text(encoding="utf-8"), Loader=_NoDupLoader)
    white_issns = set((venue_data.get("white") or {}).get("issn") or {})
    for j in medinfo_journals:
        for issn in j.get("issns") or []:
            assert issn in white_issns, f"{j['name']} 的 ISSN {issn} 缺失于 config/venue_lists.yaml white.issn"


def test_render_and_summarize_cover_mixed_big4_and_medinfo():
    papers = [
        _paper("LLM triage", family="NEJM", journal="NEJM", concepts=["Large Language Models"], doi="10.1/m1"),
        _paper("EHR foundation model", family="MedInfo", journal="JAMIA", concepts=["Large Language Models"], doi="10.1/m2"),
    ]
    rep = FR.compute_frontier_report(papers, date_range=(date(2026, 12, 1), date(2026, 12, 9)))
    md = FR.render_radar_markdown(rep, summary="跨刊综述")
    assert md.startswith("# 医学顶刊与医学信息学前沿概念雷达（2026-12-01 → 2026-12-09）")
    assert "MedInfo: 1" in md and "NEJM: 1" in md

    seen_prompts = []

    class _FakeLLM:
        def call(self, prompt, model=None, max_tokens=1500):
            seen_prompts.append(prompt)
            return "总结输出"

    out = FR.summarize_frontier(rep, _FakeLLM(), research_interests="MNAR in EHR")
    assert out == "总结输出"
    assert "JCR Medical Informatics" in seen_prompts[0]
    assert "NEJM/Lancet/JAMA/BMJ" in seen_prompts[0]


def _make_workflow_settings(tmp_path: Path) -> ScholarSettings:
    tmp_path.mkdir(parents=True, exist_ok=True)
    env_file = tmp_path / "scholar_test.env"
    env_file.write_text(
        "GMAIL__CREDENTIALS_PATH=fake/creds.json\n"
        "GMAIL__TOKEN_PATH=fake/token.json\n"
        "LLM__PROVIDER=deepseek\n"
        "LLM__OPENAI_API_KEY=FAKE_KEY\n"
        "LLM__MODEL=deepseek-v4-flash\n",
        encoding="utf-8",
    )
    settings = ScholarSettings.from_env_file(env_file)
    settings.processing.output_dir = tmp_path / "out"
    settings.processing.notes_dir = tmp_path / "notes"
    settings.processing.external_sources_enabled = False
    settings.processing.auto_mark_read = False
    settings.processing.zotero_enabled = False
    settings.processing.translate_abstracts = False
    settings.processing.generate_summary = False
    return settings


def test_processing_settings_frontier_radar_defaults(tmp_path):
    settings = _make_workflow_settings(tmp_path)
    p = settings.processing
    assert p.frontier_radar_enabled is True
    assert p.frontier_radar_groups == ["big4_flagship", "big4_ai_digital", "big4_sisters", "med_informatics_top20"]
    assert p.frontier_radar_days == 0
    assert p.frontier_radar_source == "pubmed"
    assert p.frontier_radar_max_per_journal == 150
    assert p.frontier_radar_exclude_commentary is False
    assert p.frontier_radar_summarize is True
    assert p.frontier_radar_min_freq == 2


def test_workflow_execute_runs_step2_3_and_writes_outputs(tmp_path, monkeypatch):
    settings = _make_workflow_settings(tmp_path)
    settings.processing.days_to_fetch = 9
    settings.processing.filter_mode = "llm"
    wf = W.ScholarWorkflow(settings)

    step_order = []
    monkeypatch.setattr(wf, "_step_fetch_emails", lambda: step_order.append("1"))
    monkeypatch.setattr(wf, "_step_parse_emails", lambda: step_order.append("2"))

    def _ext():
        step_order.append("2.2")

    orig_radar = wf._step_run_frontier_radar

    def _wrapped_radar():
        step_order.append("2.3")
        return orig_radar()

    monkeypatch.setattr(wf, "_step_fetch_external_sources", _ext)
    monkeypatch.setattr(wf, "_step_run_frontier_radar", _wrapped_radar)
    monkeypatch.setattr(wf, "_step_filter_papers", lambda: step_order.append("2.5"))
    monkeypatch.setattr(wf, "_flag_in_library", lambda: step_order.append("2.6"))
    monkeypatch.setattr(wf, "_calculate_rule_based_priority", lambda: step_order.append("3"))

    captured_fetch = {}

    def _fake_fetch(journals, date_range, **kw):
        captured_fetch["n_journals"] = len(journals)
        captured_fetch["date_range"] = date_range
        captured_fetch["max_per_journal"] = kw.get("max_per_journal")
        return [
            _paper("Paper 1", family="NEJM", journal="NEJM", concepts=["Missing Data", "Causal Inference"], doi="10.1/r1"),
            _paper("Paper 2", family="MedInfo", journal="JAMIA", concepts=["Missing Data", "EHR"], doi="10.1/r2"),
            _paper("Paper 3", family="Lancet", journal="The Lancet", concepts=["EHR"], doi="10.1/r3"),
        ]

    monkeypatch.setattr(FR, "fetch_journal_papers", _fake_fetch)
    monkeypatch.setattr(FR, "summarize_frontier", lambda rep, llm, **kw: "模拟 LLM 前沿综述")
    monkeypatch.setattr(wf, "_create_llm_client", lambda: object())

    output = wf.execute()
    assert isinstance(output, DigestOutput)
    assert step_order == ["1", "2", "2.2", "2.3", "2.5", "2.6", "3"]
    assert captured_fetch["date_range"] == (date.today() - timedelta(days=9), date.today())
    assert captured_fetch["max_per_journal"] == 150
    assert captured_fetch["n_journals"] == 32  # 4 big4_flagship + 6 big4_ai_digital + 6 big4_sisters + 20 med_informatics_top20 - 4 overlap

    today_str = date.today().strftime("%Y-%m-%d")
    radar_md = wf.output_dir / f"frontier_radar_{today_str}.md"
    radar_json = wf.output_dir / f"frontier_radar_{today_str}.json"
    assert radar_md.is_file()
    assert radar_json.is_file()
    assert not list(wf.output_dir.glob("frontier_radar_*.tmp-*"))
    assert "模拟 LLM 前沿综述" in radar_md.read_text(encoding="utf-8")
    radar_payload = json.loads(radar_json.read_text(encoding="utf-8"))
    assert radar_payload["total_papers"] == 3
    assert radar_payload["summary"] == "模拟 LLM 前沿综述"

    digest_md = (wf.output_dir / f"{wf.run_id}.md").read_text(encoding="utf-8")
    assert "## 🔭 本周顶刊与医学信息学前沿雷达" in digest_md
    assert f"[{radar_md.name}]({radar_md.name})" in digest_md
    assert "Missing Data" in digest_md
    assert "EHR" in digest_md

    stats = json.loads((wf.output_dir / f"{wf.run_id}_stats.json").read_text(encoding="utf-8"))
    assert stats["frontier_radar_file"] == str(radar_md)
    assert stats["frontier_radar_json_file"] == str(radar_json)
    assert stats["frontier_radar_papers"] == 3
    assert "Missing Data" in stats["frontier_radar_top_concepts"]


def test_workflow_isolates_radar_errors_and_llm_summary_errors(tmp_path, monkeypatch):
    # 1. 外层抓取异常：只 warning + notify，不阻断 digest
    settings = _make_workflow_settings(tmp_path)
    wf = W.ScholarWorkflow(settings)
    monkeypatch.setattr(wf, "_step_fetch_emails", lambda: None)
    monkeypatch.setattr(wf, "_step_parse_emails", lambda: None)
    monkeypatch.setattr(wf, "_step_fetch_external_sources", lambda: None)
    monkeypatch.setattr(wf, "_step_filter_papers", lambda: None)
    monkeypatch.setattr(wf, "_flag_in_library", lambda: None)
    monkeypatch.setattr(wf, "_calculate_rule_based_priority", lambda: None)

    notifies = []
    monkeypatch.setattr(W, "notify", lambda title, msg: notifies.append((title, msg)))

    def _boom(*a, **kw):
        raise RuntimeError("PubMed 网络故障")

    monkeypatch.setattr(FR, "fetch_journal_papers", _boom)
    out = wf.execute()
    assert isinstance(out, DigestOutput)
    assert wf.frontier_radar_report is None
    assert len(notifies) == 1
    assert notifies[0][0] == "Scholar digest"
    assert "前沿雷达失败" in notifies[0][1]
    stats = json.loads((wf.output_dir / f"{wf.run_id}_stats.json").read_text(encoding="utf-8"))
    assert "frontier_radar_file" not in stats

    # 2. 内层 LLM 总结失败：统计产物照常落盘
    wf2 = W.ScholarWorkflow(_make_workflow_settings(tmp_path / "sub"))
    wf2.settings.processing.filter_mode = "llm"
    monkeypatch.setattr(wf2, "_step_fetch_emails", lambda: None)
    monkeypatch.setattr(wf2, "_step_parse_emails", lambda: None)
    monkeypatch.setattr(wf2, "_step_fetch_external_sources", lambda: None)
    monkeypatch.setattr(wf2, "_step_filter_papers", lambda: None)
    monkeypatch.setattr(wf2, "_flag_in_library", lambda: None)
    monkeypatch.setattr(wf2, "_calculate_rule_based_priority", lambda: None)
    monkeypatch.setattr(wf2, "_create_llm_client", lambda: object())
    monkeypatch.setattr(
        FR,
        "fetch_journal_papers",
        lambda *a, **kw: [
            _paper("P1", family="NEJM", concepts=["Sepsis"], doi="10.1/s1"),
            _paper("P2", family="MedInfo", concepts=["Sepsis"], doi="10.1/s2"),
        ],
    )
    monkeypatch.setattr(FR, "summarize_frontier", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("LLM 429")))
    wf2.execute()
    assert wf2.frontier_radar_report is not None
    assert wf2.frontier_radar_md_path is not None and wf2.frontier_radar_md_path.is_file()
    assert "summary" not in wf2.frontier_radar_report


def test_workflow_skips_radar_on_date_range_backfill(tmp_path, monkeypatch):
    settings = _make_workflow_settings(tmp_path)
    wf = W.ScholarWorkflow(settings)
    wf.date_range = (date(2026, 1, 1), date(2026, 1, 31))

    called = []
    monkeypatch.setattr(FR, "fetch_journal_papers", lambda *a, **kw: called.append(True) or [])
    wf._step_run_frontier_radar()
    assert called == []
    assert wf.frontier_radar_report is None


def test_cli_flags_for_frontier_radar_and_dry_run(tmp_path, monkeypatch):
    parser = argparse.ArgumentParser()
    CLI.add_digest_arguments(parser)
    parsed = parser.parse_args(["--no-frontier-radar", "--frontier-groups", "big4_flagship,med_informatics_top20"])
    assert parsed.no_frontier_radar is True
    assert parsed.frontier_groups == "big4_flagship,med_informatics_top20"

    captured = {}

    class _FakeWF:
        def __init__(self, settings):
            self.settings = settings
            self.date_range = None
            self.allow_note_overwrite = False
            captured["settings"] = settings

        def execute(self):
            return SimpleNamespace(total_emails=0, total_papers=0, segments=[], fields_distribution={})

    monkeypatch.setattr(CLI, "ScholarWorkflow", _FakeWF)

    # 1. --no-frontier-radar + --frontier-groups
    s1 = _make_workflow_settings(tmp_path / "c1")
    args1 = parser.parse_args(["--no-frontier-radar", "--frontier-groups", "big4_flagship,med_informatics_top20"])
    args1.all = False
    args1.days = None
    args1.max_emails = None
    args1.batch_size = None
    args1.provider = None
    args1.model = None
    args1.no_translate = True
    args1.no_summary = True
    args1.no_mark_read = True
    args1.output_dir = None
    args1.debug = False
    args1.filter_mode = "keyword"
    args1.external = False
    args1.no_external = True
    args1.zotero = False
    args1.no_zotero = True
    args1.close_read = False
    args1.dry_run = False
    args1.month = None
    args1.since = None
    args1.until = None
    args1.overwrite_notes = False
    args1.export_csv = False
    CLI.run_digest(args1, s1)
    assert captured["settings"].processing.frontier_radar_enabled is False
    assert captured["settings"].processing.frontier_radar_groups == ["big4_flagship", "med_informatics_top20"]

    # 2. --dry-run forces frontier_radar_enabled = False even if --frontier-radar was set
    s2 = _make_workflow_settings(tmp_path / "c2")
    args2 = parser.parse_args(["--frontier-radar", "--dry-run"])
    for k, v in vars(args1).items():
        if k not in ("frontier_radar", "no_frontier_radar", "frontier_groups", "dry_run"):
            setattr(args2, k, v)
    CLI.run_digest(args2, s2)
    assert captured["settings"].processing.frontier_radar_enabled is False

    # 3. --frontier-radar enables when disabled in settings (non-dry-run)
    s3 = _make_workflow_settings(tmp_path / "c3")
    s3.processing.frontier_radar_enabled = False
    args3 = parser.parse_args(["--frontier-radar"])
    for k, v in vars(args1).items():
        if k not in ("frontier_radar", "no_frontier_radar", "frontier_groups", "dry_run"):
            setattr(args3, k, v)
    CLI.run_digest(args3, s3)
    assert captured["settings"].processing.frontier_radar_enabled is True


def test_fetch_journal_papers_passes_edat_datetype():
    captured = []

    class _FakeCli:
        def search_pubmed(self, query, max_results=25, date_range=None, *, sort="date", datetype="pdat"):
            captured.append({"query": query, "max_results": max_results, "date_range": date_range,
                             "sort": sort, "datetype": datetype})
            return []

    journals = [{"name": "JAMA Network Open", "family": "JAMA", "pubmed_ta": "JAMA Netw Open", "issns": ["2574-3805"]}]
    FR.fetch_journal_papers(journals, (date(2026, 12, 6), date(2026, 12, 14)), client=_FakeCli())
    assert len(captured) == 1
    assert captured[0]["datetype"] == "edat"
    assert captured[0]["sort"] == "date"


def test_search_pubmed_maps_sort_date_to_pub_date():
    import httpx
    from src.scholar.academic_search import AcademicSearchClient

    sorts = []

    def handler(req):
        if "esearch" in req.url.path:
            sorts.append(req.url.params.get("sort"))
            return httpx.Response(200, json={"esearchresult": {"idlist": []}})
        return httpx.Response(200, text="<PubmedArticleSet></PubmedArticleSet>")

    client = AcademicSearchClient()
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        client.search_pubmed("MNAR", max_results=5, date_range=(date(2026, 12, 6), date(2026, 12, 14)),
                             sort="date", datetype="pdat")
        client.search_pubmed("MNAR", max_results=5, date_range=(date(2026, 12, 6), date(2026, 12, 14)),
                             sort="date", datetype="edat")
        client.search_pubmed("MNAR", max_results=5, date_range=(date(2026, 12, 6), date(2026, 12, 14)),
                             sort="relevance", datetype="edat")
    finally:
        client._client.close()
    assert sorts == ["pub_date", None, "relevance"]
