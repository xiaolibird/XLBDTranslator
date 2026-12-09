# -*- coding: utf-8 -*-
"""多研究方向 profile 切换与下游耦合消解回归测试。"""
import json

import pytest

from src.scholar import auto_triage as AT
from src.scholar import journal_screen as JS
from src.scholar import pdf_ingest as PI
from src.scholar import research_profile as RP
from src.scholar import workflow as WF
from src.scholar.schema import PaperMetadata, PaperSegment, ScholarSettings
import scripts.manage_profile as MP


@pytest.fixture
def isolated_profiles(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    active_file = tmp_path / "active_profile"
    monkeypatch.setattr(RP, "PROFILES_DIR", profiles_dir)
    monkeypatch.setattr(RP, "ACTIVE_PROFILE_FILE", active_file)
    monkeypatch.delenv(RP.ENV_PROFILE_KEY, raising=False)
    RP.clear_profile_cache()
    yield profiles_dir, active_file
    monkeypatch.delenv(RP.ENV_PROFILE_KEY, raising=False)
    RP.clear_profile_cache()


def test_default_profile_is_valid():
    assert RP.validate_profile("default") == []
    assert RP.get_active_profile_name() in ("default",) or isinstance(RP.get_active_profile_name(), str)


def test_overlay_inheritance_and_null_deletion(isolated_profiles):
    profiles_dir, _ = isolated_profiles
    (profiles_dir / "causal.yaml").write_text(
        "name: causal\n"
        "description: Causal ML overlay\n"
        "interests: Focus strictly on causal discovery and transportability.\n"
        "journal_blacklist_categories:\n"
        "  A-医学影像视觉: null\n"
        "  Z-新增黑名单:\n"
        "    - \"metaverse\"\n",
        encoding="utf-8",
    )
    prof = RP.get_profile(name="causal")
    assert prof["interests"] == "Focus strictly on causal discovery and transportability."
    assert "A-医学影像视觉" not in prof["journal_blacklist_categories"]
    assert prof["journal_blacklist_categories"]["Z-新增黑名单"] == ["metaverse"]
    assert "B-可穿戴传感器移动健康" in prof["journal_blacklist_categories"]
    assert "inclusion_dims" in prof


def test_extends_chain_and_cycle_detection(isolated_profiles):
    profiles_dir, _ = isolated_profiles
    (profiles_dir / "p1.yaml").write_text("extends: p2\ninterests: A\n", encoding="utf-8")
    (profiles_dir / "p2.yaml").write_text("extends: p1\ninterests: B\n", encoding="utf-8")
    with pytest.raises(ValueError, match="循环"):
        RP.get_profile(name="p1")


def test_standalone_profile_isolation_and_covid_off_by_default(isolated_profiles):
    profiles_dir, active_file = isolated_profiles
    (profiles_dir / "oncology.yaml").write_text(
        "name: oncology\n"
        "description: Clinical oncology & immunotherapy trials\n"
        "standalone: true\n"
        "interests: Solid tumor immunotherapy biomarkers and RCT evidence.\n"
        "inclusion_dims: |\n"
        "  A. Checkpoint inhibitor RCT\n"
        "  B. Tumor microenvironment biomarker\n"
        "exclusion_dims: |\n"
        "  X1. Pure bioinformatics pipeline without clinical cohort\n"
        "bucket_labels:\n"
        "  A: 免疫检查点试验\n"
        "  B: 微环境标志物\n"
        "must_keep_buckets:\n"
        "  - A\n"
        "whitelist_keywords:\n"
        "  - \"immunotherapy\"\n"
        "  - \"PD-L1\"\n"
        "journal_blacklist_categories:\n"
        "  P-动物实验:\n"
        "    - \"murine\"\n"
        "    - \"xenograft\"\n"
        "journal_screen:\n"
        "  exemptions:\n"
        "    P-: [\"PD-L1\"]\n"
        "pdf_ingest:\n"
        "  contamination_example_terms: [\"免疫检查点\"]\n"
        "topics_file: \"config/topics_oncology.yaml\"\n"
        "search_queries:\n"
        "  pubmed:\n"
        "    - '\"immunotherapy\"[tiab]'\n",
        encoding="utf-8",
    )
    assert RP.validate_profile("oncology") == []
    active_file.write_text("oncology\n", encoding="utf-8")
    RP.clear_profile_cache()

    prof = RP.get_profile()
    assert prof["standalone"] is True
    assert RP.is_covid_filter_enabled() is False
    assert "mnar" not in " ".join(prof["whitelist_keywords"]).lower()
    assert RP.get_bucket_legend_markdown() == "A-免疫检查点试验 · B-微环境标志物"
    assert RP.get_topics_file().name == "topics_oncology.yaml"
    assert RP.get_search_queries() == {"pubmed": ['"immunotherapy"[tiab]']}
    assert RP.get_must_keep_buckets() == ["A"]
    assert "与 A 沾边" in RP.get_must_keep_rule_text()

    # journal_screen live refresh & generic exemptions
    assert JS._hit_blacklist("Murine model of lung cancer") == ("P-动物实验", "murine")
    assert JS._hit_blacklist("Murine PD-L1 translational validation") is None
    # covid filter disabled under standalone profile
    assert RP.is_covid_filter_enabled() is False

    # auto_triage criteria override vs fallback
    prompt_default = AT.build_prompt([{"paper_id": "1", "title": "T"}])
    assert "ICU/EHR" in prompt_default
    (profiles_dir / "oncology.yaml").write_text(
        (profiles_dir / "oncology.yaml").read_text(encoding="utf-8")
        + "auto_triage_criteria: '自定义肿瘤入库标准：优先多中心三期 RCT。'\n",
        encoding="utf-8",
    )
    RP.clear_profile_cache()
    prompt_custom = AT.build_prompt([{"paper_id": "1", "title": "T"}])
    assert "自定义肿瘤入库标准" in prompt_custom
    assert "ICU/EHR" not in prompt_custom

    # pdf_ingest avoids hardcoded MNAR when standalone overrides contamination terms
    synth = PI._synth_prompt("[]", "Oncology focus", None)
    assert "免疫检查点" in synth
    assert "归类成 MNAR" not in synth

    # workflow filter prompt renders profile placeholders & changes fingerprint
    env_f = profiles_dir.parent / "s.env"
    env_f.write_text("LLM__PROVIDER=fake\nLLM__MODEL=m\n", encoding="utf-8")
    ws = ScholarSettings.from_env_file(env_f)
    ws.processing.output_dir = profiles_dir.parent / "wf_out"
    ws.processing.research_interests = prof["interests"]
    wf = WF.ScholarWorkflow(ws)
    seg = PaperSegment(
        segment_id=1,
        paper_id="p1",
        original_abstract="PD-L1 clinical trial.",
        metadata=PaperMetadata(paper_id="p1", title="Checkpoint trial", source_email_id="e1"),
    )
    p_txt = wf._build_filter_prompt([seg])
    assert "免疫检查点" in p_txt or "Checkpoint inhibitor RCT" in p_txt
    assert "with A" in p_txt or "与 A 沾边" in p_txt
    assert "ImputeFormer" not in p_txt


def test_short_keyword_word_boundary_no_substring_false_hit():
    # "coherent" contains "ehr", "summary" contains "mar" -> must NOT trigger EHR/MAR safeguards
    assert JS._hit_blacklist("Single-cell atlas with coherent design") == ("D-纯组学测序", "single-cell")
    assert JS._hit_blacklist("Single-cell EHR atlas") is None


def test_env_precedence_and_validation_errors(isolated_profiles, monkeypatch):
    profiles_dir, active_file = isolated_profiles
    (profiles_dir / "bad.yaml").write_text(
        "standalone: true\n"
        "interests: Test only\n"
        "bucket_labels:\n"
        "  A: Alpha\n"
        "must_keep_buckets: [\"Z\"]\n",
        encoding="utf-8",
    )
    errs = RP.validate_profile("bad")
    assert any("inclusion_dims" in e for e in errs)
    assert any("must_keep_buckets" in e for e in errs)

    active_file.write_text("bad\n", encoding="utf-8")
    monkeypatch.setenv(RP.ENV_PROFILE_KEY, "default")
    assert RP.get_active_profile_name() == "default"
    with pytest.raises(ValueError, match="非法 profile 名称"):
        RP.apply_profile_arg("../etc/passwd")


def test_manage_profile_cli_lifecycle(isolated_profiles, capsys):
    profiles_dir, active_file = isolated_profiles
    assert MP.main(["create", "cardiology", "--standalone", "--description", "Cardiology research"]) == 0
    assert (profiles_dir / "cardiology.yaml").exists()
    assert MP.main(["validate", "cardiology"]) == 0
    assert MP.main(["use", "cardiology"]) == 0
    assert active_file.read_text(encoding="utf-8").strip() == "cardiology"
    assert MP.main(["list", "--json"]) == 0
    # clear prior output lines before parsing JSON
    capsys.readouterr()
    assert MP.main(["list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert any(r["name"] == "cardiology" and r["active"] for r in rows)
    assert MP.main(["diff", "cardiology"]) == 0
    assert MP.main(["use", "default"]) == 0
