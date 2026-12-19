# -*- coding: utf-8 -*-
"""周/按需入库（src/scholar/ingest.py + scripts/ingest_notes.py）。

盯住三件容易静默出错的事：
1. **无裁决的 digest 产物不得入库**——目录里躺着 4700+ 条早期未经筛选的抽取结果，
   放进来等于把 Scholar 告警原样倒进札记库。
2. **--pick 的序号必须对应去重后的清单**，否则「入第 3 篇」入的是别的论文。
3. 周 label 的命名要被 notes_index 的 NOTE_MD_RE 认、被 vault 的 month_key 折回月份，
   否则周文件进不了索引/图谱。
"""
import json
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.scholar import ingest as ING              # noqa: E402
from src.scholar.schema import (DigestOutput, DigestStatus, FilterDecision,  # noqa: E402
                                PaperField, PaperMetadata, PaperSegment)

REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "scripts" / "ingest_notes.py"


# ---------------- 造数据 ----------------

def _seg(sid, title, doi=None, decided=True, verdict="included", score=0.5, bucket=("G",)):
    meta = PaperMetadata(paper_id="p{}".format(sid), title=title, authors=["A B"],
                         doi=doi, field=PaperField.OTHER, source_type="gmail")
    seg = PaperSegment(segment_id=sid, paper_id=meta.paper_id, original_abstract="abs",
                       metadata=meta, status=DigestStatus.COMPLETED, priority_score=score)
    if decided:
        seg.filter_decision = FilterDecision(
            paper_id=meta.paper_id, title=title, verdict=verdict,
            decision="INCLUDE" if verdict == "included" else "EXCLUDE",
            stage="llm_judge", reason="r", one_line="一句话", bucket=list(bucket))
    return seg


def _write_digest(dirp: Path, stamp: str, segs):
    out = DigestOutput(digest_id=stamp, title="t", total_emails=1, emails_processed=[],
                       total_papers=len(segs), segments=list(segs),
                       status=DigestStatus.COMPLETED)
    p = dirp / "digest_{}.json".format(stamp)
    out.save_to_file(p)
    return p


@pytest.fixture
def digest_dir(tmp_path):
    d = tmp_path / "digests"
    d.mkdir()
    return d


# ---------------- A. 周历 ----------------

@pytest.mark.parametrize("day,monday", [
    ("2026-07-27", "2026-07-27"),      # 周一本身
    ("2026-07-29", "2026-07-27"),      # 周三
    ("2026-08-02", "2026-07-27"),      # 周日（ISO 周末，仍属上周一）
    ("2026-08-03", "2026-08-03"),      # 下周一
])
def test_week_monday(day, monday):
    d = datetime.strptime(day, "%Y-%m-%d").date()
    assert ING.week_label(d) == monday


def test_week_label_is_accepted_by_notes_index_and_vault():
    """周文件名必须被索引认、被 vault 折回月份，否则周札记进不了索引/图谱。"""
    from src.scholar.notes_index import NOTE_MD_RE
    from src.scholar.vault import month_key
    label = ING.week_label(date(2026, 7, 29))
    m = NOTE_MD_RE.match("科研札记_{}_全文精读.md".format(label))
    assert m and m.group(1) == "2026-07-27"
    assert month_key({"month": "2026-07-27"}) == "2026-07"


@pytest.mark.parametrize("label,ok", [
    ("2026-07", True),                    # 月度回填
    ("2026-07-27", True),                 # 周札记 / 日期专题批次
    ("2026-07-27-HuiyingLiang", True),    # 作者语料通读批次
    ("2026-07-27-审稿人A", True),          # 批次名允许中文
    ("2026-07-27_HuiyingLiang", False),   # 下划线是系列分隔符，不能出现在批次名里
    ("2026年7月", False),
])
def test_batch_label_is_accepted_by_notes_index(label, ok):
    """带批次名的专题札记也必须进索引——否则精读了却在文献库里检索不到。"""
    from src.scholar.notes_index import NOTE_MD_RE
    from src.scholar.vault import month_key
    m = NOTE_MD_RE.match("科研札记_{}_全文精读.md".format(label))
    assert bool(m) is ok
    if ok:
        assert m.group(1) == label
        assert month_key({"month": label}) == "2026-07"   # 图谱仍折回同一个月度页


# ---------------- B. digest 复用 ----------------

def test_undecided_segments_are_never_ingested(digest_dir):
    """回归：早期 digest 产物没有 filter_decision，那是**未经筛选**的原始抽取结果。"""
    _write_digest(digest_dir, "20260727_090000",
                  [_seg(1, "有裁决"), _seg(2, "无裁决", decided=False)])
    segs = ING.load_digest_segments(digest_dir)
    assert [s.metadata.title for s in segs] == ["有裁决"]


def test_excluded_segments_are_not_ingested(digest_dir):
    _write_digest(digest_dir, "20260727_090000",
                  [_seg(1, "入选"), _seg(2, "排除", verdict="excluded")])
    assert [s.metadata.title for s in ING.load_digest_segments(digest_dir)] == ["入选"]


def test_dedup_across_runs_in_same_week(digest_dir):
    """同周多次重跑 + 相邻周 8 天窗口重叠 → 同一篇会出现多次，只能收一条。"""
    _write_digest(digest_dir, "20260727_090000", [_seg(1, "同一篇", doi="10.1/x")])
    _write_digest(digest_dir, "20260727_140000", [_seg(9, "同一篇", doi="10.1/x")])
    assert len(ING.load_digest_segments(digest_dir)) == 1


def test_window_filters_by_run_timestamp(digest_dir):
    _write_digest(digest_dir, "20260720_090000", [_seg(1, "上周")])
    _write_digest(digest_dir, "20260727_090000", [_seg(2, "本周")])
    got = ING.load_digest_segments(digest_dir, since=date(2026, 7, 27), until=date(2026, 8, 2))
    assert [s.metadata.title for s in got] == ["本周"]


def test_sidecar_files_are_not_parsed_as_runs(digest_dir):
    """digest_xxx_excluded.json / _stats.json 与正片同前缀，误当 run 读会把排除项捞回来。"""
    _write_digest(digest_dir, "20260727_090000", [_seg(1, "正片")])
    (digest_dir / "digest_20260727_090000_excluded.json").write_text(
        json.dumps({"papers": []}), encoding="utf-8")
    (digest_dir / "digest_20260727_090000_stats.json").write_text("{}", encoding="utf-8")
    assert len(ING.digest_runs(digest_dir)) == 1


def test_corrupt_digest_does_not_abort_the_batch(digest_dir):
    _write_digest(digest_dir, "20260727_090000", [_seg(1, "好的")])
    (digest_dir / "digest_20260727_100000.json").write_text("{ 坏 json", encoding="utf-8")
    assert [s.metadata.title for s in ING.load_digest_segments(digest_dir)] == ["好的"]


def test_sorted_by_priority_desc(digest_dir):
    _write_digest(digest_dir, "20260727_090000",
                  [_seg(1, "低", score=0.1), _seg(2, "高", score=0.9), _seg(3, "中", score=0.5)])
    assert [s.metadata.title for s in ING.load_digest_segments(digest_dir)] == ["高", "中", "低"]


# ---------------- C. --pick 解析 ----------------

def _parse_pick(spec, n):
    import importlib.util
    spec_ = importlib.util.spec_from_file_location("ing_cli", CLI)
    mod = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(mod)
    return mod.parse_pick(spec, n)


@pytest.mark.parametrize("spec,want", [
    ("2,3,5", [1, 2, 4]),
    ("1-3", [0, 1, 2]),
    ("1-2,5", [0, 1, 4]),
    ("3,3,3", [2]),                 # 去重
    (" 2 , 4 ", [1, 3]),
])
def test_parse_pick(spec, want):
    assert _parse_pick(spec, 5) == want


@pytest.mark.parametrize("spec", ["0", "6", "3-9", "4-2", "abc", "1-"])
def test_parse_pick_rejects_bad_input(spec):
    """越界必须报错而不是静默截断——少入库比乱入库更难被发现。"""
    with pytest.raises(ValueError):
        _parse_pick(spec, 5)


# ---------------- D. 标识符解析 ----------------

@pytest.mark.parametrize("text,want", [
    ("10.1/a\n10.2/b", ["10.1/a", "10.2/b"]),
    ("# 注释\n\n10.1/a\n", ["10.1/a"]),
    ("  10.1/a  ", ["10.1/a"]),
    ("10.1/a#page=2", ["10.1/a#page=2"]),      # 行内 # 不是注释（DOI 里合法）
])
def test_parse_identifiers(text, want):
    assert ING.parse_identifiers(text) == want


@pytest.mark.parametrize("s", ["2504.08919", "arXiv:2504.08919", "ARXIV:2504.08919v2"])
def test_arxiv_pattern(s):
    assert ING.ARXIV_RE.match(s).group(1) == "2504.08919"


@pytest.mark.parametrize("s,want", [
    ("10.1038/s41746-025-01234-5", "10.1038/s41746-025-01234-5"),
    ("https://doi.org/10.1001/jama.2025.9876", "10.1001/jama.2025.9876"),
])
def test_doi_pattern(s, want):
    assert ING.DOI_RE.search(s).group(1) == want


def test_plain_title_is_not_mistaken_for_id():
    t = "Learning Meta-Features for AutoML"
    assert not ING.ARXIV_RE.match(t) and not ING.DOI_RE.search(t)


# ---------------- E. CLI 契约 ----------------

def _run(*args, cwd=REPO):
    return subprocess.run([sys.executable, str(CLI), *args], cwd=str(cwd),
                          capture_output=True, text=True,
                          env={"PYTHONPATH": str(REPO), "PATH": "/usr/bin:/bin"})


def test_cli_missing_config_exits_2(tmp_path):
    r = _run("--config", str(tmp_path / "nope.env"), "--list")
    assert r.returncode == 2


def test_cli_bad_date_exits_2():
    r = _run("--week", "2026/07/27", "--list")
    assert r.returncode == 2


def test_cli_pick_and_auto_are_mutually_exclusive():
    r = _run("--pick", "1", "--auto")
    assert r.returncode == 2 and "互斥" in (r.stderr + r.stdout)


def test_cli_empty_window_exits_1(tmp_path):
    if not (REPO / "config" / "scholar.env").exists():
        pytest.skip("本机无真实 config/scholar.env（gitignore，CI 必缺），CLI 走不到空窗早退")
    r = _run("--digest-dir", str(tmp_path), "--list")
    assert r.returncode == 1


def test_cli_malformed_label_exits_2():
    """回归：--label 2026-7 会写出 NOTE_MD_RE 认不出的札记文件——md 落盘、退出 0，
    但对索引/seen/向量库全部不可见，下月 digest 把同批论文当新论文重复精读。
    必须在 argparse 层退 2（配置/输入错误），根本走不到写盘。"""
    for bad in ["2026-7", "2026-13", "test", "2026-07_x"]:
        r = _run("--label", bad, "--list")
        assert r.returncode == 2, bad
        assert "札记标签" in (r.stderr + r.stdout), bad


def test_cli_batch_label_passes_arg_parsing(tmp_path):
    """专题批次标签（如作者语料通读的 2026-07-27-HuiyingLiang）是存量在用的合法形状，
    校验不能收紧误伤——应穿过参数解析走到空窗早退（1），而不是参数错误（2）。"""
    if not (REPO / "config" / "scholar.env").exists():
        pytest.skip("本机无真实 config/scholar.env（gitignore，CI 必缺），CLI 走不到空窗早退")
    r = _run("--label", "2026-07-27-HuiyingLiang",
             "--digest-dir", str(tmp_path), "--list")
    assert r.returncode == 1


# ---------------- F. 精读故障批门控 ----------------

def _settings(tmp_path):
    from src.scholar.schema import ScholarSettings
    env_file = tmp_path / "scholar_test.env"
    env_file.write_text(
        "GMAIL__CREDENTIALS_PATH=fake/creds.json\n"
        "GMAIL__TOKEN_PATH=fake/token.json\n"
        "LLM__PROVIDER=gemini\n"
        "LLM__GEMINI_API_KEY=FAKE_KEY_FOR_TEST\n"
        "LLM__MODEL=fake-model\n",
        encoding="utf-8",
    )
    s = ScholarSettings.from_env_file(env_file)
    s.processing.notes_dir = tmp_path / "notes"
    s.processing.output_dir = tmp_path / "out"
    return s


def _mock_pipeline(monkeypatch, done):
    """把网络/LLM 依赖全 mock 掉，只留 run_ingest 的门控逻辑。done 为精读成功篇数。"""
    monkeypatch.setattr(ING, "enrich_segments", lambda segs, email, ts, **k: (0, 0, 0))
    monkeypatch.setattr(ING, "resolve_citekeys",
                        lambda segs, base: {s.paper_id: None for s in segs})
    import src.scholar.closereading as closereading
    monkeypatch.setattr(closereading, "close_read_segments", lambda *a, **k: done)
    import src.scholar.llm_client as llm_client
    monkeypatch.setattr(llm_client, "LLMClient", lambda cfg: type('Mock', (), {'close': lambda self: None, 'call': lambda self, *a, **k: ''})())


def test_closeread_zero_success_raises_and_writes_nothing(tmp_path, monkeypatch):
    """精读 0/N 成功=LLM 通路故障批：必须 raise、不写终稿——否则降级札记被
    seen 去重永久固化（周度没有 --force 入口），只能人工翻库才发现。"""
    settings = _settings(tmp_path)
    _mock_pipeline(monkeypatch, done=0)
    import src.scholar.notes as notes
    written = []
    monkeypatch.setattr(notes, "write_notes",
                        lambda *a, **k: written.append(1))

    segs = [_seg(1, "A", doi="10.1/a"), _seg(2, "B", doi="10.1/b")]
    with pytest.raises(RuntimeError, match="全文精读 0/"):
        ING.run_ingest(segs, settings, "2026-07-27", top_n=5, close_read=True, seen=set())
    assert not written
    notes_dir = tmp_path / "notes"
    assert not notes_dir.exists() or not list(notes_dir.glob("*.md"))  # 无新 md 落盘


def test_closeread_partial_success_still_writes(tmp_path, monkeypatch):
    """done>=1 的部分成功照常写盘（保守阈值）：正常周不因个别论文精读失败而拦截。"""
    settings = _settings(tmp_path)
    _mock_pipeline(monkeypatch, done=1)
    import src.scholar.notes as notes
    monkeypatch.setattr(
        notes, "write_notes",
        lambda *a, **k: {"note_path": str(tmp_path / "n.md"), "docx_path": None})

    segs = [_seg(1, "A", doi="10.1/a"), _seg(2, "B", doi="10.1/b")]
    rep = ING.run_ingest(segs, settings, "2026-07-27", top_n=5, close_read=True, seen=set())
    assert rep["status"] == "ok" and rep["count"] == 2


def test_run_ingest_forwards_tail_and_route_budgets(tmp_path, monkeypatch):
    """R2-3.11：run_ingest 必须把 tail/四路额度这些 settings 透传给 close_read_segments——
    删掉那几行，周度 ingest（launchd 无人值守）就静默回到单轮读/四路全关，而既有的
    close_read_segments 桩都是 `(segments, *a, **k)` 吞掉 kwargs、不看内容。"""
    settings = _settings(tmp_path)
    # 设成非默认值：删掉透传后 close_read_segments 会落到自己的默认签名值，这里立刻露馅
    settings.processing.closeread_tail_max_chars = 7777
    settings.processing.closeread_tail_max_chunks = 9
    settings.processing.fulltext_extra_max_per_batch = 12
    settings.processing.fulltext_host_breaker_failures = 5
    monkeypatch.setattr(ING, "enrich_segments", lambda segs, email, ts, **k: (0, 0, 0))
    monkeypatch.setattr(ING, "resolve_citekeys",
                        lambda segs, base: {s.paper_id: None for s in segs})
    import src.scholar.closereading as closereading
    import src.scholar.llm_client as llm_client
    got = {}

    def fake_close_read_segments(segments, *a, **k):
        got.update(k)
        return 1
    monkeypatch.setattr(closereading, "close_read_segments", fake_close_read_segments)
    monkeypatch.setattr(llm_client, "LLMClient",
                        lambda cfg: type('Mock', (), {'close': lambda self: None})())
    import src.scholar.notes as notes
    monkeypatch.setattr(notes, "write_notes",
                        lambda *a, **k: {"note_path": str(tmp_path / "n.md"), "docx_path": None})

    rep = ING.run_ingest([_seg(1, "A", doi="10.1/a")], settings, "2026-08-03",
                         top_n=1, close_read=True, seen=set())
    assert rep["status"] == "ok"
    assert got["tail_max_chars"] == 7777
    assert got["tail_max_chunks"] == 9
    assert got["extra_max_per_batch"] == 12
    assert got["host_breaker_failures"] == 5


# ---------------- G. 周札记覆盖保护（同 label 第二次入库不得整篇覆盖丢弃上一批） ----------------

def _seed_existing_note(notes_dir: Path, label: str, dedup_keys):
    """伪造一份"已存在"的周札记 md + sidecar（模拟上一批已入库的内容）。"""
    notes_dir.mkdir(parents=True, exist_ok=True)
    stem = "科研札记_{}_全文精读".format(label)
    (notes_dir / "{}.md".format(stem)).write_text("# 既有周札记\n", encoding="utf-8")
    sidecar = {"schema_version": 1, "papers": [
        {"citekey": "old{}".format(i), "dedup_key": k} for i, k in enumerate(dedup_keys)]}
    (notes_dir / "{}.index.json".format(stem)).write_text(
        json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")


def test_second_batch_dropping_existing_paper_is_rejected(tmp_path, monkeypatch):
    """回归：本批不含既有周札记里的全部论文时，拒绝整篇覆盖（否则上一批论文
    连同其 citekey/索引条目一起被抹掉），且不得实际调用 write_notes。"""
    settings = _settings(tmp_path)
    _mock_pipeline(monkeypatch, done=1)
    notes_dir = tmp_path / "notes"
    old_seg = _seg(1, "上批论文", doi="10.1/old")
    _seed_existing_note(notes_dir, "2026-07-27", [ING.dedup_key(old_seg.metadata)])

    import src.scholar.notes as notes
    written = []
    monkeypatch.setattr(notes, "write_notes", lambda *a, **k: written.append(1))

    new_segs = [_seg(2, "本批论文", doi="10.1/new")]  # 不含上批那篇
    with pytest.raises(RuntimeError, match="拒绝写入"):
        ING.run_ingest(new_segs, settings, "2026-07-27", top_n=5, close_read=True, seen=set())
    assert not written
    # 既有文件必须原样保留，不能被本次调用动过
    assert (notes_dir / "科研札记_2026-07-27_全文精读.md").read_text(encoding="utf-8") == "# 既有周札记\n"


def test_second_batch_covering_existing_paper_still_writes(tmp_path, monkeypatch):
    """本批（含新论文）完整覆盖既有周札记里的全部论文时，允许照常写入。"""
    settings = _settings(tmp_path)
    _mock_pipeline(monkeypatch, done=1)
    notes_dir = tmp_path / "notes"
    kept_seg = _seg(1, "上批论文", doi="10.1/old")
    _seed_existing_note(notes_dir, "2026-07-27", [ING.dedup_key(kept_seg.metadata)])

    import src.scholar.notes as notes
    monkeypatch.setattr(
        notes, "write_notes",
        lambda *a, **k: {"note_path": str(notes_dir / "n.md"), "docx_path": None})

    new_segs = [_seg(1, "上批论文", doi="10.1/old"), _seg(2, "本批论文", doi="10.1/new")]
    rep = ING.run_ingest(new_segs, settings, "2026-07-27", top_n=5, close_read=True, seen=set())
    assert rep["status"] == "ok" and rep["count"] == 2


def test_no_existing_note_writes_without_guard_interference(tmp_path, monkeypatch):
    """同名周札记不存在时，守卫不应误挡首次入库。"""
    settings = _settings(tmp_path)
    _mock_pipeline(monkeypatch, done=1)
    notes_dir = tmp_path / "notes"

    import src.scholar.notes as notes
    monkeypatch.setattr(
        notes, "write_notes",
        lambda *a, **k: {"note_path": str(notes_dir / "n.md"), "docx_path": None})

    segs = [_seg(1, "首批论文", doi="10.1/first")]
    rep = ING.run_ingest(segs, settings, "2026-08-03", top_n=5, close_read=True, seen=set())
    assert rep["status"] == "ok" and rep["count"] == 1


def test_existing_note_with_unreadable_sidecar_is_rejected(tmp_path, monkeypatch):
    """既有 md 存在但 sidecar 缺失/损坏：无法确认既有内容，必须保守拒绝而非
    静默当作"无既有内容"直接覆盖。"""
    settings = _settings(tmp_path)
    _mock_pipeline(monkeypatch, done=1)
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    stem = "科研札记_2026-07-27_全文精读"
    (notes_dir / "{}.md".format(stem)).write_text("# 既有周札记\n", encoding="utf-8")
    (notes_dir / "{}.index.json".format(stem)).write_text("{ 坏 json", encoding="utf-8")

    import src.scholar.notes as notes
    written = []
    monkeypatch.setattr(notes, "write_notes", lambda *a, **k: written.append(1))

    segs = [_seg(2, "本批论文", doi="10.1/new")]
    with pytest.raises(RuntimeError, match="无法读取"):
        ING.run_ingest(segs, settings, "2026-07-27", top_n=5, close_read=True, seen=set())
    assert not written


def test_run_ingest_excludes_own_week_note_citekeys_from_existing_ckeys(tmp_path, monkeypatch):
    """回归 FIX-1（ingest 侧同源坑）：本批完整覆盖既有周札记（正常改写路径）时，
    existing_ckeys 不该包含这份周札记自己的旧 citekey——否则兜底键生成会把上一轮的
    base 键判成「库内已占用」而加消歧后缀，来回改名（citekey 抖动）。守卫链路虽已
    挡住大多数场景，这里防御式验证 write_notes 收到的 existing_citekeys 确实排除了
    本周文件、但仍含别的周文件的键。"""
    settings = _settings(tmp_path)
    _mock_pipeline(monkeypatch, done=1)
    notes_dir = tmp_path / "notes"
    kept_seg = _seg(1, "上批论文", doi="10.1/old")
    _seed_existing_note(notes_dir, "2026-07-27", [ING.dedup_key(kept_seg.metadata)])

    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "literature_index.json").write_text(json.dumps({"papers": [
        {"citekey": "wang2024Missing", "note_file": "科研札记_2026-07-27_全文精读.md"},
        {"citekey": "other2023Key", "note_file": "科研札记_2026-06-01_全文精读.md"},
    ]}, ensure_ascii=False), encoding="utf-8")

    import src.scholar.notes as notes
    captured = {}

    def fake_write_notes(segs, citekeys, **k):
        captured["existing_citekeys"] = set(k.get("existing_citekeys") or set())
        return {"note_path": str(notes_dir / "n.md"), "docx_path": None}

    monkeypatch.setattr(notes, "write_notes", fake_write_notes)

    new_segs = [_seg(1, "上批论文", doi="10.1/old"), _seg(2, "本批论文", doi="10.1/new")]
    rep = ING.run_ingest(new_segs, settings, "2026-07-27", top_n=5, close_read=True, seen=set())

    assert rep["status"] == "ok"
    assert "wang2024Missing" not in captured["existing_citekeys"]
    assert "other2023Key" in captured["existing_citekeys"]


def _seed_note_with_close_reading(notes_dir: Path, label: str, citekey: str,
                                  doi: str, title: str):
    """伪造一份带全文精读节的既有周札记 md + sidecar（格式按 notes._paper_section 契约）。"""
    notes_dir.mkdir(parents=True, exist_ok=True)
    stem = "科研札记_{}_全文精读".format(label)
    md = "\n".join([
        "# 科研札记 · {}".format(label), "",
        "## 🔴 高 1. {} [@{}]".format(title, citekey), "",
        "**DOI**: [{0}](https://doi.org/{0})".format(doi), "",
        "### 摘要", "", "abs", "",
        "### 全文精读 · 来源 `arxiv`", "",
        "**【关键结论】**",
        "- 〔可引用证据〕效应量 0.42。",
        "- 普通句子。", "",
        "# 参考文献", ""])
    (notes_dir / "{}.md".format(stem)).write_text(md, encoding="utf-8")
    sidecar = {"schema_version": 3, "papers": [
        {"citekey": citekey, "doi": doi, "title": title,
         "dedup_key": "doi:{}".format(doi)}]}
    (notes_dir / "{}.index.json".format(stem)).write_text(
        json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")


def _mock_enrich_and_citekeys(monkeypatch):
    monkeypatch.setattr(ING, "enrich_segments", lambda segs, email, ts, **k: (0, 0, 0))
    monkeypatch.setattr(ING, "resolve_citekeys",
                        lambda segs, base: {s.paper_id: None for s in segs})
    import src.scholar.llm_client as llm_client
    monkeypatch.setattr(llm_client, "LLMClient",
                        lambda cfg: type('Mock', (), {'close': lambda self: None})())


def test_merged_rerun_restores_previous_close_reading(tmp_path, monkeypatch):
    """回归（静默数据丢失）：同 label 合并重跑（本批为既有批的超集）通过覆盖守卫后，
    上一批已写盘的全文精读必须从既有 md 回读进本批——否则 top-N 重挑把旧论文挤出时
    close_reading=None，write_notes 整篇覆盖会把精读节/highlights 静默抹掉、还报成功，
    随后向量库增量同步连 chunk 一起删。这正是守卫报错文案推荐的补救路径。"""
    from src.scholar.schema import CloseReading, CloseReadSection, CloseReadSentence
    settings = _settings(tmp_path)
    notes_dir = tmp_path / "notes"
    old_seg = _seg(1, "上批论文", doi="10.1/old", score=0.9)
    _seed_note_with_close_reading(notes_dir, "2026-07-27", "old2024Key",
                                  "10.1/old", "上批论文")
    _mock_enrich_and_citekeys(monkeypatch)

    import src.scholar.closereading as closereading
    picked = {}

    def fake_close_read_segments(segments, *a, **k):
        picked["segs"] = list(segments)
        for s in segments:      # 新论文本轮拿到精读（模拟新论文挤占 top-N 名额）
            s.close_reading = CloseReading(from_full_text=True, sections=[
                CloseReadSection(heading="研究问题",
                                 sentences=[CloseReadSentence(text="新")])])
        return len(segments)

    monkeypatch.setattr(closereading, "close_read_segments", fake_close_read_segments)

    import src.scholar.notes as notes
    captured = {}

    def fake_write_notes(segs2, citekeys, **k):
        captured["segs"] = list(segs2)
        return {"note_path": str(notes_dir / "n.md"), "docx_path": None}

    monkeypatch.setattr(notes, "write_notes", fake_write_notes)

    new_seg = _seg(2, "本批新论文", doi="10.1/new", score=0.95)
    rep = ING.run_ingest([old_seg, new_seg], settings, "2026-07-27",
                         top_n=1, close_read=True, seen=set())
    assert rep["status"] == "ok"
    # 旧论文的精读从既有 md 无损回读（分节/句级 tag/普通句/来源）
    cr = old_seg.close_reading
    assert cr is not None and cr.from_full_text and cr.source == "arxiv"
    assert [sec.heading for sec in cr.sections] == ["关键结论"]
    assert [(s.tag, s.text) for s in cr.sections[0].sentences] == [
        ("可引用证据", "效应量 0.42。"), (None, "普通句子。")]
    # 已回读的旧论文不再占精读重挑名额：本轮预算全部给尚无精读的新论文
    assert picked["segs"] == [new_seg]
    # 写盘的本批两篇都带精读，整篇覆盖不再造成丢失
    assert all(s.close_reading is not None for s in captured["segs"])


def test_merged_rerun_with_all_readings_restored_skips_llm_gate(tmp_path, monkeypatch):
    """回归：合并批全部靠回读补齐精读（pending 为空）时，close_read_segments 没有
    可跑的论文、done=0 是正常态，不得误触发「全文精读 0/N」的 LLM 故障批拦截。"""
    settings = _settings(tmp_path)
    notes_dir = tmp_path / "notes"
    old_seg = _seg(1, "上批论文", doi="10.1/old")
    _seed_note_with_close_reading(notes_dir, "2026-07-27", "old2024Key",
                                  "10.1/old", "上批论文")
    _mock_enrich_and_citekeys(monkeypatch)

    import src.scholar.closereading as closereading
    monkeypatch.setattr(closereading, "close_read_segments", lambda *a, **k: 0)
    import src.scholar.notes as notes
    monkeypatch.setattr(
        notes, "write_notes",
        lambda *a, **k: {"note_path": str(notes_dir / "n.md"), "docx_path": None})

    rep = ING.run_ingest([old_seg], settings, "2026-07-27",
                         top_n=5, close_read=True, seen=set())
    assert rep["status"] == "ok" and rep["count"] == 1
    assert old_seg.close_reading is not None


# ---------------- R3-3：空窗周也必须刷索引 + 同步向量库 ----------------

def _r3_env(tmp_path):
    """最小可用 config：notes_dir 指向 tmp，绝不让早退路径碰到真实札记库。"""
    env_file = tmp_path / "scholar_r3.env"
    env_file.write_text(
        "GMAIL__CREDENTIALS_PATH=fake/creds.json\n"
        "GMAIL__TOKEN_PATH=fake/token.json\n"
        "LLM__PROVIDER=gemini\n"
        "LLM__GEMINI_API_KEY=FAKE_KEY_FOR_TEST\n"
        "LLM__MODEL=fake-model\n"
        "PROCESSING__NOTES_DIR={}\n".format(tmp_path / "notes"),
        encoding="utf-8")
    return env_file


def _load_cli():
    import importlib.util
    spec_ = importlib.util.spec_from_file_location("ing_cli_r3", CLI)
    mod = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(mod)
    return mod


def _cli_with_spy(tmp_path, monkeypatch, digest_segs, run_ingest_report=None):
    """把 CLI 的两个外部依赖钉死，只留下「早退时走不走 _refresh_index_and_vectors」这一个变量。"""
    mod = _load_cli()
    calls = []
    monkeypatch.setattr(mod, "_refresh_index_and_vectors", lambda s: calls.append(s))
    monkeypatch.setattr(mod.ing, "load_digest_segments",
                        lambda *a, **k: list(digest_segs))
    if run_ingest_report is not None:
        monkeypatch.setattr(mod.ing, "run_ingest", lambda *a, **k: run_ingest_report)
    return mod, calls


def test_empty_week_still_refreshes_index_and_vectors(tmp_path, monkeypatch):
    """R3-3：「本周无新论文」不蕴含「向量库不需要动」。

    周度 ingest 是向量库唯一的自动同步入口，而向量库会因为**入库之外**的原因变旧
    （改 citekey、改元数据、手工重建索引）。原先这条早退直接 return 1，跳过索引刷新与
    向量同步，于是只要连着几周没有新论文，陈旧状态就无限期存续——而日志上写着
    「无新论文」，读起来像一切正常。
    """
    from src.scholar import notes_index as NI
    seg = _seg(1, "Already Ingested", doi="10.1/dup")
    mod, calls = _cli_with_spy(tmp_path, monkeypatch, [seg])
    monkeypatch.setattr(NI, "load_seen_keys", lambda *a, **k: {ING.dedup_key(seg.metadata)})
    monkeypatch.setattr(mod.sys, "argv",
                        ["ingest", "--config", str(_r3_env(tmp_path)), "--auto", "--no-confirm"])

    rc = mod.main()
    assert rc == 1                       # 退出码语义不变（没有新论文可入）
    assert len(calls) == 1               # 但索引+向量同步照跑


def test_empty_after_run_ingest_still_refreshes_index_and_vectors(tmp_path, monkeypatch):
    """第二条早退（run_ingest 二次去重后为空）同理。"""
    from src.scholar import notes_index as NI
    seg = _seg(1, "New Paper", doi="10.1/new")
    mod, calls = _cli_with_spy(tmp_path, monkeypatch, [seg],
                               run_ingest_report={"status": "empty"})
    monkeypatch.setattr(NI, "load_seen_keys", lambda *a, **k: set())
    monkeypatch.setattr(mod.sys, "argv",
                        ["ingest", "--config", str(_r3_env(tmp_path)), "--auto", "--no-confirm"])

    assert mod.main() == 1
    assert len(calls) == 1


def test_read_only_entries_do_not_write_anything_on_empty_week(tmp_path, monkeypatch):
    """--list / --dry-run 是「只看不写」的入口，空窗时不得顺手刷索引写盘。"""
    from src.scholar import notes_index as NI
    seg = _seg(1, "Already Ingested", doi="10.1/dup")
    for flag in ("--list", "--dry-run"):
        mod, calls = _cli_with_spy(tmp_path, monkeypatch, [seg])
        monkeypatch.setattr(NI, "load_seen_keys", lambda *a, **k: {ING.dedup_key(seg.metadata)})
        monkeypatch.setattr(mod.sys, "argv",
                            ["ingest", "--config", str(_r3_env(tmp_path)), flag])
        assert mod.main() == 1
        assert calls == []


def test_no_index_flag_still_suppresses_the_refresh(tmp_path, monkeypatch):
    """--no-index 的语义是「收尾不刷索引」，早退路径也要一致遵守。"""
    from src.scholar import notes_index as NI
    seg = _seg(1, "Already Ingested", doi="10.1/dup")
    mod, calls = _cli_with_spy(tmp_path, monkeypatch, [seg])
    monkeypatch.setattr(NI, "load_seen_keys", lambda *a, **k: {ING.dedup_key(seg.metadata)})
    monkeypatch.setattr(mod.sys, "argv",
                        ["ingest", "--config", str(_r3_env(tmp_path)), "--auto", "--no-confirm", "--no-index"])
    assert mod.main() == 1
    assert calls == []


# ---- enrich_segments → translation_server.resolve_batch：探活 / 告警 / 命中计数 ----

def _plain_seg(i, doi=None):
    meta = PaperMetadata(paper_id="q{}".format(i), title="T{}".format(i), authors=["A B"], doi=doi)
    return PaperSegment(segment_id=i, paper_id=meta.paper_id, original_abstract="abs", metadata=meta)


def _mute_enrichers(monkeypatch):
    """把 Crossref / arXiv / PubMed 三路增强全静音，只留 translation-server 这一段可观测。"""
    import src.scholar.crossref as CR
    import src.scholar.academic_search as AS
    monkeypatch.setattr(CR, "enrich_metadata", lambda meta, email="", client=None: False)
    # by-doi 路径也必须静音：带 DOI 的 segment 会先走它，不静音就会真实出网
    monkeypatch.setattr(CR, "enrich_metadata_by_doi",
                        lambda meta, email="", client=None: "unavailable")
    monkeypatch.setattr(AS, "enrich_from_arxiv", lambda meta, client=None: False)
    monkeypatch.setattr(AS, "enrich_abstract_from_pubmed", lambda *a, **k: None)
    monkeypatch.setattr(AS, "enrich_abstract_from_openalex", lambda *a, **k: None)


def _ts_env(monkeypatch, *, available, resolver):
    """打桩探活/解析/通知，并清掉进程内「只弹一次」记忆，让每个用例从零开始。"""
    import src.scholar.translation_server as TS
    import src.utils.notify as NT
    _mute_enrichers(monkeypatch)
    monkeypatch.setattr(TS, "_ALERTED", set())
    monkeypatch.setattr(TS, "is_available", lambda url, timeout=5.0: available)
    monkeypatch.setattr(TS, "resolve_and_apply", resolver)
    sent = []
    monkeypatch.setattr(NT, "notify", lambda title, text: sent.append((title, text)))
    return sent


def _capture_logs(level="INFO"):
    from loguru import logger as _lg
    lines = []
    hid = _lg.add(lambda m: lines.append(m.record["message"]), level=level)
    return hid, lines


def _boom(*a, **k):
    raise AssertionError("这条路不该被调用")


def test_enrich_segments_ts_offline_notifies_once_and_skips(monkeypatch):
    sent = _ts_env(monkeypatch, available=False, resolver=_boom)
    segs = [_plain_seg(i, "10.1/x{}".format(i)) for i in range(3)]
    assert ING.enrich_segments(segs, "e@x", "http://ts.local:1969") == (0, 0, 0)
    assert len(sent) == 1
    title, text = sent[0]
    assert "translation-server" in text and "3 篇" in text and "ts.local:1969" in text
    # 同进程再来一批（backfill 逐月循环）：日志照记，通知不再弹
    assert ING.enrich_segments(segs, "e@x", "http://ts.local:1969") == (0, 0, 0)
    assert len(sent) == 1


def test_enrich_segments_ts_online_counts_hits_logs_and_stays_quiet(monkeypatch):
    sent = _ts_env(monkeypatch, available=True,
                   resolver=lambda meta, base_url=None, client=None: {"DOI": meta.doi} if meta.doi else None)
    hid, lines = _capture_logs()
    try:
        segs = [_plain_seg(0, "10.1/a"), _plain_seg(1), _plain_seg(2, "10.1/c")]
        cr, ax, ts = ING.enrich_segments(segs, "e@x", "http://ts.local:1969")
    finally:
        from loguru import logger as _lg
        _lg.remove(hid)
    assert ts == 2
    assert sent == []
    # 「没跑」与「跑了没命中」必须能从日志分辨
    assert any("权威解析 2/3 篇" in ln for ln in lines), lines


def test_enrich_segments_ts_online_zero_hit_alerts_once(monkeypatch):
    sent = _ts_env(monkeypatch, available=True,
                   resolver=lambda meta, base_url=None, client=None: None)
    hid, lines = _capture_logs(level="WARNING")
    try:
        segs = [_plain_seg(0, "10.1/a"), _plain_seg(1, "10.1/b")]
        assert ING.enrich_segments(segs, "e@x", "http://ts.local:1969") == (0, 0, 0)
        assert ING.enrich_segments(segs, "e@x", "http://ts.local:1969") == (0, 0, 0)
    finally:
        from loguru import logger as _lg
        _lg.remove(hid)
    # 探活过了但有标识符的论文 0 命中 = 出网断/限流/翻译器坏：告警一次，warning 每批都有
    assert len(sent) == 1 and "0/2" in sent[0][1]
    assert sum(1 for ln in lines if "探活通过但" in ln) == 2


def test_enrich_segments_ts_zero_hit_without_identifiers_is_not_an_alert(monkeypatch):
    sent = _ts_env(monkeypatch, available=True, resolver=_always_miss)
    segs = [_plain_seg(0), _plain_seg(1)]          # 无 DOI/arXiv/PMID：0 命中是正常结果
    assert ING.enrich_segments(segs, "e@x", "http://ts.local:1969") == (0, 0, 0)
    assert sent == []


def _always_miss(meta, base_url=None, client=None):
    return None


def test_enrich_segments_ts_unconfigured_never_probes(monkeypatch):
    sent = _ts_env(monkeypatch, available=True, resolver=_boom)
    import src.scholar.translation_server as TS
    monkeypatch.setattr(TS, "is_available", _boom)
    assert ING.enrich_segments([_plain_seg(0, "10.1/a")], "e@x", "") == (0, 0, 0)
    assert sent == []


def test_enrich_segments_ts_offline_notify_failure_is_swallowed(monkeypatch):
    _ts_env(monkeypatch, available=False, resolver=_boom)
    import src.utils.notify as NT

    def _broken(title, text):
        raise OSError("osascript 不可用")
    monkeypatch.setattr(NT, "notify", _broken)
    # 告警面挂了不能把入库弄挂
    assert ING.enrich_segments([_plain_seg(0, "10.1/a")], "e@x", "http://ts.local:1969") == (0, 0, 0)


def test_run_ingest_report_carries_sidecar_ok(tmp_path, monkeypatch):
    """变异 R32：周入库回执不透传 `sidecar_ok` —— sidecar 写失败（阅读深度量尺永久丢失）
    在 ingest_notes.py 的回执里就完全看不见了。两态都要透传。"""
    settings = _settings(tmp_path)
    _mock_pipeline(monkeypatch, done=1)
    import src.scholar.notes as notes
    segs = [_seg(1, "A", doi="10.1/a")]

    monkeypatch.setattr(notes, "write_notes", lambda *a, **k: {
        "note_path": str(tmp_path / "n.md"), "docx_path": None, "sidecar_ok": False,
        "sidecar_error": "ValueError: boom"})
    rep = ING.run_ingest(segs, settings, "2026-07-27", top_n=5, close_read=True, seen=set())
    assert rep["sidecar_ok"] is False

    monkeypatch.setattr(notes, "write_notes", lambda *a, **k: {
        "note_path": str(tmp_path / "n.md"), "docx_path": None, "sidecar_ok": True})
    rep = ING.run_ingest(segs, settings, "2026-08-03", top_n=5, close_read=True, seen=set())
    assert rep["sidecar_ok"] is True
    # 老形态回执（无该键）默认视为成功，不误报
    monkeypatch.setattr(notes, "write_notes", lambda *a, **k: {
        "note_path": str(tmp_path / "n.md"), "docx_path": None})
    rep = ING.run_ingest(segs, settings, "2026-08-10", top_n=5, close_read=True, seen=set())
    assert rep["sidecar_ok"] is True


def test_ingest_receipt_key_matches_what_ingest_notes_reads():
    """跨文件键名契约：回执的**生产方**（ingest.run_ingest）与**消费方**
    （scripts/ingest_notes.py 的收尾报告）必须用同一个键名。

    上面那条 test_run_ingest_report_carries_sidecar_ok 只盯生产方；两边各改一个名字时
    它照样绿，而「阅读深度量尺永久丢失、需 --force 重跑该月」这句告警会静默消失。
    """
    consumer = (Path(__file__).resolve().parent.parent / "scripts" / "ingest_notes.py").read_text(
        encoding="utf-8")
    assert 'rep.get("sidecar_ok") is False' in consumer, \
        "ingest_notes 的量尺丢失判据与 ingest 回执的键名不一致"


# ---------------------------------------------------------------- WO-8a 入库确认闸门接线

def test_confirm_gate_is_default_and_no_confirm_bypasses_it(tmp_path, monkeypatch):
    seg = _seg(1, "Pending Paper", doi="10.1/pend")
    seen_by_gate = []
    for argv_extra, env_flag, expect_gate in (([], None, True), (["--no-confirm"], None, False),
                                              ([], "1", False)):
        mod, calls = _cli_with_spy(tmp_path, monkeypatch, [seg])
        monkeypatch.setattr(mod, "_apply_confirm_gate",
                            lambda segs, *a, **k: (seen_by_gate.append(1), [])[1])
        if env_flag:
            monkeypatch.setenv("SCHOLAR_NO_CONFIRM", env_flag)
        else:
            monkeypatch.delenv("SCHOLAR_NO_CONFIRM", raising=False)
        monkeypatch.setattr(mod.sys, "argv", ["ingest", "--config", str(_r3_env(tmp_path)), "--list"] + argv_extra)
        n0 = len(seen_by_gate)
        mod.main()
        assert (len(seen_by_gate) - n0 == 1) is expect_gate


def test_gate_emptied_window_still_refreshes_index(tmp_path, monkeypatch):
    """闸门把入选全部挂起 = 本批为空，同 R3-3：不蕴含向量库不用动；退出码仍是 1。"""
    seg = _seg(1, "Pending Paper", doi="10.1/pend")
    mod, calls = _cli_with_spy(tmp_path, monkeypatch, [seg])
    monkeypatch.delenv("SCHOLAR_NO_CONFIRM", raising=False)
    monkeypatch.setattr(mod, "_apply_confirm_gate", lambda segs, *a, **k: [])
    monkeypatch.setattr(mod.sys, "argv", ["ingest", "--config", str(_r3_env(tmp_path)), "--auto"])
    assert mod.main() == 1
    assert len(calls) == 1


# ---------------- enrich 三级顺序：URL 直取 DOI → 按 DOI 精确 → 标题兜底 ----------------

def _enrich_seg(i, *, url=None, doi=None):
    meta = PaperMetadata(paper_id="p%d" % i, title="Some Clinical Title %d" % i,
                         authors=["A Author"], doi=doi, url=url)
    return PaperSegment(segment_id=i, paper_id=meta.paper_id,
                        original_abstract="abstract body", metadata=meta)


@pytest.fixture
def _enrich_mocks(monkeypatch):
    """enrich_segments 的外部依赖全 mock：不发网络、不做 TS 解析。

    返回一个 dict，调用方可改写 by_doi/title 的行为再跑 enrich_segments。
    """
    import contextlib
    from src.scholar import crossref as CR, fulltext as FT, translation_server as TS
    from src.scholar import academic_search as AS
    calls = {"by_doi": [], "title": []}
    monkeypatch.setattr(FT, "ipv4_client", lambda **k: contextlib.nullcontext())
    monkeypatch.setattr(TS, "resolve_batch", lambda *a, **k: {})
    monkeypatch.setattr(AS, "enrich_abstract_from_pubmed", lambda *a, **k: None)
    monkeypatch.setattr(AS, "enrich_abstract_from_openalex", lambda *a, **k: None)
    monkeypatch.setattr(AS, "enrich_from_arxiv", lambda *a, **k: False)

    def _by_doi(meta, email="", client=None):
        calls["by_doi"].append(meta.doi)
        return calls.get("by_doi_ret", "verified")

    def _title(meta, email="", client=None):
        calls["title"].append(meta.doi)
        if not meta.doi:
            meta.doi = "10.9999/from-title"
        return True

    monkeypatch.setattr(CR, "enrich_metadata_by_doi", _by_doi)
    monkeypatch.setattr(CR, "enrich_metadata", _title)
    return calls


def test_enrich_url_doi_then_by_doi_skips_title(_enrich_mocks):
    """URL 自带 DOI：直取（真函数）→ by_doi 命中 → 不再做标题检索。"""
    seg = _enrich_seg(1, url="https://link.springer.com/article/10.1186/s12882-026-05534-4")
    cr, ax, ts = ING.enrich_segments([seg], "x@y.z", ts_url="")
    assert cr == 1
    assert seg.metadata.doi == "10.1186/s12882-026-05534-4"
    assert _enrich_mocks["by_doi"] == ["10.1186/s12882-026-05534-4"]
    assert _enrich_mocks["title"] == []          # 精确命中就不再走标题


def test_enrich_url_doi_unproven_is_reverted_before_title(_enrich_mocks):
    """URL 直取的 DOI 被判定标题明确不符（mismatch）：清掉再走标题检索，
    不把可疑 DOI 焊进身份键。404/网络故障走另外两条保留分支（见下）。"""
    _enrich_mocks["by_doi_ret"] = "mismatch"
    seg = _enrich_seg(2, url="https://journals.sagepub.com/doi/full/10.1177/20503121261510268")
    cr, ax, ts = ING.enrich_segments([seg], "x@y.z", ts_url="")
    assert cr == 1
    assert _enrich_mocks["by_doi"] == ["10.1177/20503121261510268"]
    assert _enrich_mocks["title"] == [None]      # 进标题路径时 DOI 已被清掉
    assert seg.metadata.doi == "10.9999/from-title"


def test_enrich_url_doi_404_is_kept(_enrich_mocks):
    """Crossref 404（DataCite 等合法非 Crossref DOI）：URL DOI 保留，走标题补字段。
    R1 敌意审 MAJOR：404 不是可疑证据。"""
    _enrich_mocks["by_doi_ret"] = "not_found"
    seg = _enrich_seg(4, url="https://doi.org/10.1234/datacite-work")
    ING.enrich_segments([seg], "x@y.z", ts_url="")
    assert _enrich_mocks["by_doi"] == ["10.1234/datacite-work"]
    assert _enrich_mocks["title"] == ["10.1234/datacite-work"]   # DOI 带进标题路径
    assert seg.metadata.doi == "10.1234/datacite-work"           # 未被清掉


def test_enrich_url_doi_network_failure_is_kept(_enrich_mocks):
    """网络/429 耗尽：DOI 保留（线路故障不是可疑证据）。"""
    _enrich_mocks["by_doi_ret"] = "unavailable"
    seg = _enrich_seg(5, url="https://link.springer.com/article/10.1007/s10618-020-00724-6")
    ING.enrich_segments([seg], "x@y.z", ts_url="")
    assert seg.metadata.doi == "10.1007/s10618-020-00724-6"


def test_enrich_existing_doi_survives_by_doi_miss(_enrich_mocks):
    """既有 DOI（feed/TS 给的）by_doi 未命中：保留不清，走标题检索补字段。"""
    _enrich_mocks["by_doi_ret"] = "unavailable"
    seg = _enrich_seg(3, doi="10.9999/preexisting")
    ING.enrich_segments([seg], "x@y.z", ts_url="")
    assert _enrich_mocks["by_doi"] == ["10.9999/preexisting"]
    assert _enrich_mocks["title"] == ["10.9999/preexisting"]
    assert seg.metadata.doi == "10.9999/preexisting"


def test_zero_intake_window_also_refreshes_index(tmp_path, monkeypatch):
    """R1 敌意审：digest 窗口**零入选**（不是闸门挂起）的空批也必须刷索引+向量库。
    此前 `if gated_empty and …` 把这条路排除了——向量库要等 watcher 或下周。"""
    mod, calls = _cli_with_spy(tmp_path, monkeypatch, [])     # 窗口里一篇入选都没有
    monkeypatch.delenv("SCHOLAR_NO_CONFIRM", raising=False)
    monkeypatch.setattr(mod.sys, "argv",
                        ["ingest", "--config", str(_r3_env(tmp_path)), "--auto", "--no-confirm"])
    rc = mod.main()
    assert rc == 1                       # 空窗退出码语义不变
    assert len(calls) == 1               # 但索引+向量同步照跑


def test_enrich_url_doi_mismatch_then_title_failure_stays_none(_enrich_mocks, monkeypatch):
    """mismatch 清除 URL DOI 后，标题检索也失败：DOI 保持 None（不复活）。"""
    from src.scholar import crossref as CR
    _enrich_mocks["by_doi_ret"] = "mismatch"
    # 标题路径这次真的失败（不给新 DOI、返回 False）
    monkeypatch.setattr(CR, "enrich_metadata", lambda meta, email="", client=None: False)
    seg = _enrich_seg(6, url="https://journals.sagepub.com/doi/full/10.1177/20503121261510268")
    ING.enrich_segments([seg], "x@y.z", ts_url="")
    assert seg.metadata.doi is None


def test_enrich_existing_doi_mismatch_not_cleared(_enrich_mocks):
    """既有非 URL DOI 在 mismatch 时不清（只有 URL 直取的候选才可被清除）。"""
    _enrich_mocks["by_doi_ret"] = "mismatch"
    seg = _enrich_seg(7, doi="10.9999/preexisting")
    ING.enrich_segments([seg], "x@y.z", ts_url="")
    assert seg.metadata.doi == "10.9999/preexisting"


def test_enrich_segments_falls_back_to_openalex_and_avoids_double_count(_enrich_mocks, monkeypatch):
    from loguru import logger as _lg
    from src.scholar import academic_search as AS

    monkeypatch.setattr(AS, "enrich_abstract_from_pubmed", lambda *a, **k: "Still truncated…")
    monkeypatch.setattr(AS, "enrich_abstract_from_openalex",
                        lambda *a, **k: "Complete abstract from OpenAlex covering all methods and results.")
    seg = _enrich_seg(8, doi="10.1016/j.ceh.2026.12.002")
    seg.original_abstract = "Short…"
    seg.translated_abstract = "旧截断中文摘要"
    infos = []
    hid = _lg.add(lambda m: infos.append(str(m)), level="INFO")
    try:
        ING.enrich_segments([seg], "x@y.z", ts_url="")
    finally:
        _lg.remove(hid)
    assert any("PubMed 补/扩摘要：1 篇" in ln for ln in infos)
    assert any("OpenAlex 补/扩摘要：1 篇" in ln for ln in infos)
    assert seg.original_abstract == "Complete abstract from OpenAlex covering all methods and results."
    assert seg.translated_abstract is None  # 旧截断译文已清空，避免 notes.py 渲染过时摘要

    # PubMed 已返回完整摘要时不得再调 OpenAlex，并同样清空旧截断译文
    monkeypatch.setattr(AS, "enrich_abstract_from_pubmed", lambda *a, **k: "Complete PubMed abstract.")
    monkeypatch.setattr(AS, "enrich_abstract_from_openalex",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call OpenAlex")))
    seg2 = _enrich_seg(9, doi="10.1186/s13054-026-06467-y")
    seg2.original_abstract = "Short…"
    seg2.translated_abstract = "旧译文"
    ING.enrich_segments([seg2], "x@y.z", ts_url="")
    assert seg2.original_abstract == "Complete PubMed abstract."
    assert seg2.translated_abstract is None


def test_run_ingest_logs_deep_fallback_reason_summary(tmp_path, monkeypatch):
    from loguru import logger as _lg
    import src.scholar.closereading as closereading
    import src.scholar.llm_client as llm_client
    import src.scholar.notes as notes

    settings = _settings(tmp_path)
    monkeypatch.setattr(ING, "enrich_segments", lambda segs, email, ts, **k: (0, 0, 0))
    monkeypatch.setattr(ING, "resolve_citekeys", lambda segs, base: {s.paper_id: None for s in segs})

    def _fake_crs(segments, *a, diag=None, **k):
        assert isinstance(diag, dict)
        diag[segments[0].paper_id] = {"deep_fallback_reason": "汇总超时"}
        return 1

    monkeypatch.setattr(closereading, "close_read_segments", _fake_crs)
    monkeypatch.setattr(llm_client, "LLMClient", lambda cfg: type("M", (), {"close": lambda self: None})())
    monkeypatch.setattr(notes, "write_notes", lambda *a, **k: {"note_path": str(tmp_path / "n.md"), "docx_path": None})

    warns = []
    hid = _lg.add(lambda m: warns.append(str(m)), level="WARNING")
    try:
        rep = ING.run_ingest([_seg(1, "A", doi="10.1/a")], settings, "2026-12-14",
                             top_n=1, close_read=True, seen=set())
    finally:
        _lg.remove(hid)
    assert rep["status"] == "ok"
    assert any("分块深读回退单跳 1 篇" in w and "汇总超时" in w for w in warns)
