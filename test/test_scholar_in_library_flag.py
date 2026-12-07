# -*- coding: utf-8 -*-
"""跨周重复推送标注（Step 2.6 `_flag_in_library`）回归测试。

背景：Alert 会在论文入库后数周内反复推送同一篇；digest 的 seen 去重只管单次运行，
LLM 裁决层靠 RAG 自命中判「重复 → MAYBE」会漏（2026-12-07：dan2027 重推仍判
INCLUDE 0.71、占 Top 5 第三位）。修复 = Step 2.6 拿 literature_index 做确定性比对：
dedup_key 命中或规范标题全等 → seg.in_library = 库内 citekey，digest md 打 ♻️ 徽标，
Top 5 让位（cli 侧过滤，不在本测试范围）。

覆盖：
1. dedup_key 命中（digest 条目带 DOI，与库内键相同）；
2. 标题全等命中（dan2027 场景：digest 条目无 DOI 退标题键，库内键是 doi: 档——
   键不同但规范标题全等，仍要标上）；
3. 短/残标题（规范长度 <16）不进标题表，不误标；
4. 新论文不标（对照）；
5. 索引缺失不崩溃、全部不标（首次运行场景）；
6. `_step_generate_output` 的 md 带 ♻️ 徽标行、stats 带 in_library_count。

全部离线：不涉及网络/LLM 调用。
"""
import json
from pathlib import Path

from src.scholar.schema import PaperMetadata, PaperSegment
from src.scholar.workflow import ScholarWorkflow

MINIMAL_ENV = """
GMAIL__CREDENTIALS_PATH=fake/creds.json
GMAIL__TOKEN_PATH=fake/token.json
LLM__PROVIDER=gemini
LLM__GEMINI_API_KEY=FAKE_KEY_FOR_TEST
LLM__MODEL=fake-model
"""


def _make_settings(tmp_path: Path):
    from src.scholar.schema import ScholarSettings

    env_file = tmp_path / "scholar_test.env"
    env_file.write_text(MINIMAL_ENV, encoding="utf-8")
    settings = ScholarSettings.from_env_file(env_file)
    settings.processing.output_dir = tmp_path / "out"
    settings.processing.notes_dir = tmp_path / "notes"
    return settings


def _make_paper(segment_id: int, title: str, **meta_kwargs) -> PaperSegment:
    return PaperSegment(
        segment_id=segment_id,
        paper_id="paper_{}".format(segment_id),
        metadata=PaperMetadata(
            paper_id="paper_{}".format(segment_id),
            title=title,
            source_email_id="email_1",
            **meta_kwargs,
        ),
    )


def _write_index(notes_dir: Path, papers):
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "literature_index.json").write_text(
        json.dumps({"papers": papers}, ensure_ascii=False), encoding="utf-8")


LONG_TITLE = "Missingness-Aware Dual-Path Graph Contrastive Learning for Clinical Outcome Prediction"


def _library_entries():
    """dan2027 的库内形状：dedup_key 是 doi: 档，标题与重推条目逐字相同。"""
    return [{
        "citekey": "dan2027Missingnessaware",
        "dedup_key": "doi:10.1016/j.eswa.2026.135138",
        "doi": "10.1016/j.eswa.2026.135138",
        "title": LONG_TITLE,
    }, {
        "citekey": "short2026Truncated",
        "dedup_key": "doi:10.1/x",
        "doi": "10.1/x",
        "title": "Healthcare Analytics",   # 残标题：规范长 19 < 24，不进标题表（用例 3 用）
    }]


def test_flag_by_dedup_key(tmp_path):
    """digest 条目带同 DOI → dedup_key 直接命中"""
    wf = ScholarWorkflow(_make_settings(tmp_path))
    _write_index(Path(wf.settings.processing.notes_dir), _library_entries())
    seg = _make_paper(1, "Some other title", doi="10.1016/j.eswa.2026.135138")
    wf.segments = [seg]

    wf._flag_in_library()
    assert seg.in_library == "dan2027Missingnessaware"


def test_flag_by_normalized_title_when_doi_absent(tmp_path):
    """dan2027 场景：digest 条目无 DOI（键退到 title:），库内键是 doi: 档——键不命中，
    但规范标题全等（大小写/标点差异归一后）仍要标上。"""
    wf = ScholarWorkflow(_make_settings(tmp_path))
    _write_index(Path(wf.settings.processing.notes_dir), _library_entries())
    seg = _make_paper(2, "missingness-aware dual-path graph contrastive learning for clinical outcome prediction")
    wf.segments = [seg]

    wf._flag_in_library()
    assert seg.in_library == "dan2027Missingnessaware"


def test_short_truncated_title_not_matched(tmp_path):
    """残标题不进标题表：与库内残标题逐字相同的新论文不被误标。
    库内实测残标题 "Healthcare Analytics"（规范长 19）与 "ICU ADMISSION
    PREDICTION"（规范长 22）都低于 24 的收录线。"""
    from src.scholar._citekey_utils import _norm_title
    assert len(_norm_title("Healthcare Analytics")) < 24
    assert len(_norm_title("ICU ADMISSION PREDICTION")) < 24
    entries = [{"citekey": "x2026Short", "dedup_key": "doi:10.2/y",
                "doi": "10.2/y", "title": "Healthcare Analytics"}]
    wf = ScholarWorkflow(_make_settings(tmp_path))
    _write_index(Path(wf.settings.processing.notes_dir), entries)
    seg = _make_paper(3, "Healthcare Analytics")
    wf.segments = [seg]

    wf._flag_in_library()
    assert seg.in_library is None


def test_new_paper_not_flagged(tmp_path):
    """对照：库内没有的论文不标"""
    wf = ScholarWorkflow(_make_settings(tmp_path))
    _write_index(Path(wf.settings.processing.notes_dir), _library_entries())
    seg = _make_paper(4, "A Brand New Paper About Something Else Entirely")
    wf.segments = [seg]

    wf._flag_in_library()
    assert seg.in_library is None


def test_missing_index_no_crash_no_flags(tmp_path):
    """首次运行/新环境：索引不存在 → 不崩溃、全部不标"""
    wf = ScholarWorkflow(_make_settings(tmp_path))
    seg = _make_paper(5, LONG_TITLE)
    wf.segments = [seg]

    wf._flag_in_library()
    assert seg.in_library is None


def test_generate_output_marks_and_counts(tmp_path):
    """端到端： flagged 条目在 digest md 里有 ♻️ 徽标行，stats 带 in_library_count"""
    wf = ScholarWorkflow(_make_settings(tmp_path))
    _write_index(Path(wf.settings.processing.notes_dir), _library_entries())
    dup = _make_paper(6, LONG_TITLE)
    fresh = _make_paper(7, "A Brand New Paper About Something Else Entirely")
    wf.segments = [dup, fresh]
    wf.processed_emails = []
    wf.excluded = []

    wf._flag_in_library()
    output = wf._step_generate_output()

    assert dup.in_library == "dan2027Missingnessaware"
    assert fresh.in_library is None

    md = (wf.output_dir / "{}.md".format(wf.run_id)).read_text(encoding="utf-8")
    assert "♻️ 已在库 [@dan2027Missingnessaware]" in md
    # 新论文条目不带徽标
    fresh_block = md.split("A Brand New Paper About Something Else Entirely", 1)[1]
    fresh_block = fresh_block.split("### ", 1)[0]
    assert "♻️" not in fresh_block

    stats = json.loads((wf.output_dir / "{}_stats.json".format(wf.run_id)).read_text(encoding="utf-8"))
    assert stats["in_library_count"] == 1
    assert output is not None
