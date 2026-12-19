# -*- coding: utf-8 -*-
"""安全隔离与流水线可靠性回归测试：claude CLI 锁定参数、单请求错误不切链、PDF 资源隔离、
BibTeX 转义、稿件引用检查、确认队列与周入库互斥、入库退出码及检索/书目/缓存/雷达修复。"""
import gc
import importlib.util
import json
import subprocess
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from src.scholar.llm_client import LLMClient, _NonSwitchableAgentError  # noqa: E402
from src.scholar.schema import LLMSettings  # noqa: E402


def _import_script(name):
    spec = importlib.util.spec_from_file_location("_wa_" + name, REPO / "scripts" / (name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ====================================================================== claude CLI 锁定参数

_AGENT_CONN = {'cli_path': '/usr/bin/claude', 'model': 'sonnet', 'provider': 'claude-agent',
               'name': 'claude-agent'}


def _agent_proc(envelope, returncode=0):
    return MagicMock(returncode=returncode, stdout=json.dumps(envelope), stderr='')


def test_scholar_agent_cmd_disables_tools_and_prompts():
    client = LLMClient(LLMSettings(provider="claude-agent", model="sonnet"))
    with patch('src.scholar.llm_client.subprocess.run',
               return_value=_agent_proc({"is_error": False, "result": "ok"})) as run:
        assert client._call_agent(_AGENT_CONN, "p", "sonnet", False) == "ok"
    cmd = run.call_args[0][0]
    assert cmd[:2] == ['/usr/bin/claude', '-p']
    assert cmd[cmd.index('--tools') + 1] == ''
    assert '--strict-mcp-config' in cmd
    assert cmd[cmd.index('--permission-mode') + 1] == 'dontAsk'
    assert cmd[cmd.index('--permission-prompts') + 1] == 'none'
    assert '--max-turns' not in cmd


def _translator(monkeypatch):
    from src.translator import agent as agent_mod
    from src.core.schema import Settings

    def _init(self, settings):
        self.settings = settings
        self.cli_path = "/usr/local/bin/claude"
        self.model = "sonnet"
        self._cwd = "/tmp"
        self._formal_phase = True

    monkeypatch.setattr(agent_mod.ClaudeAgentTranslator, "__init__", _init)
    return agent_mod, agent_mod.ClaudeAgentTranslator(Settings.model_construct())


def test_translator_text_call_runs_without_tools(monkeypatch):
    agent_mod, t = _translator(monkeypatch)
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["cwd"] = cmd, kw.get("cwd")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"is_error": False, "result": "ok"}), "")

    monkeypatch.setattr(agent_mod.subprocess, "run", fake_run)
    assert t._run_cli("x") == "ok"
    cmd = seen["cmd"]
    assert cmd[cmd.index('--tools') + 1] == ''
    assert '--strict-mcp-config' in cmd and '--max-turns' not in cmd
    assert cmd[cmd.index('--permission-prompts') + 1] == 'none'
    assert seen["cwd"] == "/tmp"


def test_translator_vision_allows_only_read_and_runs_in_image_dir(monkeypatch, tmp_path):
    agent_mod, t = _translator(monkeypatch)
    img = tmp_path / "imgs" / "page_0001.jpg"
    img.parent.mkdir()
    img.write_bytes(b"x")
    t.prompt_manager = SimpleNamespace(format_vision_prompt=lambda ctx, glossary="": "V")
    t._build_system_instruction = lambda use_vision=False: "SYS"
    t._parse_json_response = lambda raw_text, is_dict_like: {"translation": "译文"}
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["cwd"] = cmd, kw.get("cwd")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"is_error": False, "result": "{}"}), "")

    monkeypatch.setattr(agent_mod.subprocess, "run", fake_run)
    assert t._call_vision_api(str(img), "ctx") == "译文"
    cmd = seen["cmd"]
    assert cmd[cmd.index('--tools') + 1] == 'Read'
    assert cmd[cmd.index('--allowedTools') + 1] == 'Read'
    assert '--strict-mcp-config' in cmd and '--max-turns' not in cmd
    assert seen["cwd"] == str(img.resolve().parent)


# ====================================================================== 单请求错误不切链

@pytest.mark.parametrize("env", [
    {"is_error": True, "terminal_reason": "api_error",
     "result": "API Error: 400 messages.0.content: invalid image"},
    {"is_error": True, "terminal_reason": "prompt_too_long", "errors": ["Prompt is too long"]},
])
def test_per_request_failure_is_not_switchable_and_keeps_chain(env):
    client = LLMClient(LLMSettings(provider="claude-agent", model="sonnet",
                                   fallback_providers="gemini"))
    client._conn = dict(_AGENT_CONN, chain_idx=0)
    with patch('src.scholar.llm_client.subprocess.run', return_value=_agent_proc(env, 1)) as run, \
         patch('src.scholar.llm_client.time.sleep'):
        with pytest.raises(_NonSwitchableAgentError):
            client.call("p", json_mode=True)
    assert run.call_count == 1
    assert client._chain_idx == 0 and client._conn is not None and client._conn['name'] == 'claude-agent'
    assert client._is_switchable(_NonSwitchableAgentError("claude CLI x")) is False


def test_auth_failure_still_switches_sticky():
    client = LLMClient(LLMSettings(provider="claude-agent", model="sonnet"))
    env = {"is_error": True, "terminal_reason": "api_error", "result": "API Error: 401 unauthorized"}
    with patch('src.scholar.llm_client.subprocess.run', return_value=_agent_proc(env, 1)):
        with pytest.raises(RuntimeError) as ei:
            client._call_agent(_AGENT_CONN, "p", "sonnet", True)
    assert not isinstance(ei.value, _NonSwitchableAgentError)
    assert client._is_switchable(ei.value) is True


def test_model_not_found_404_still_switches():
    client = LLMClient(LLMSettings(provider="claude-agent", model="sonnet"))
    env = {"is_error": True, "terminal_reason": "api_error", "result": "API Error: 404 model not found"}
    with patch('src.scholar.llm_client.subprocess.run', return_value=_agent_proc(env, 1)):
        with pytest.raises(RuntimeError) as ei:
            client._call_agent(_AGENT_CONN, "p", "sonnet", True)
    assert not isinstance(ei.value, _NonSwitchableAgentError)
    assert client._is_switchable(ei.value) is True


def test_content_refusal_4xx_keeps_soft_switch():
    client = LLMClient(LLMSettings(provider="claude-agent", model="sonnet"))
    env = {"is_error": True, "terminal_reason": "api_error",
           "result": "API Error: 400 Output blocked by content filtering policy"}
    with patch('src.scholar.llm_client.subprocess.run', return_value=_agent_proc(env, 1)):
        with pytest.raises(RuntimeError) as ei:
            client._call_agent(_AGENT_CONN, "p", "sonnet", True)
    assert not isinstance(ei.value, _NonSwitchableAgentError)
    assert client._is_content_refusal(ei.value) is True


# ====================================================================== PDF 渲染资源隔离

def test_safe_url_fetcher_confines_resources(tmp_path):
    from src.renderer.pdf import _make_safe_url_fetcher
    out_dir, img_dir, other = tmp_path / "out", tmp_path / "proj" / "images", tmp_path / "secret"
    for d in (out_dir, img_dir, other):
        d.mkdir(parents=True)
    (img_dir / "p.png").write_bytes(b"\x89PNG")
    (out_dir / "a.png").write_bytes(b"\x89PNG")
    (other / "b.png").write_bytes(b"\x89PNG")
    (out_dir / "notes.txt").write_text("x")
    fetch = _make_safe_url_fetcher(out_dir, None, [img_dir])

    assert fetch((out_dir / "a.png").as_uri())
    assert fetch((img_dir / "p.png").as_uri())
    assert fetch("data:image/png;base64,iVBORw0KGgo=")
    for bad in ("https://example.com/x.png", "http://127.0.0.1/a.css",
                (other / "b.png").as_uri(), (out_dir / "notes.txt").as_uri(),
                (out_dir / ".." / "secret" / "b.png").as_uri(), "data:text/html,<b>x</b>"):
        with pytest.raises(ValueError):
            fetch(bad)


def test_dangerous_raw_html_escaped_outside_code():
    from src.renderer.pdf import _escape_dangerous_html
    md = ("正文 <script>alert(1)</script> 与 <IFRAME src=x>\n"
          "<!-- PAGE_MARKER_0 -->\n"
          "行内 `<script>` 保留\n"
          "```html\n<script>keep()</script>\n```\n"
          "**粗体** <em>ok</em> <link rel=stylesheet href=http://x>\n")
    out = _escape_dangerous_html(md)
    assert "&lt;script>alert(1)&lt;/script>" in out and "&lt;IFRAME" in out
    assert "&lt;link" in out and "<em>ok</em>" in out and "**粗体**" in out
    assert "<!-- PAGE_MARKER_0 -->" in out
    assert "`<script>`" in out and "<script>keep()</script>" in out


def test_html_title_is_escaped():
    from src.renderer.pdf import PDFRenderer
    r = PDFRenderer.__new__(PDFRenderer)
    r.css_path = None
    html = r._create_html_template("<p>x</p>", "A</title><script>x</script>", "A</title><script>x</script>")
    assert "<title>A&lt;/title&gt;&lt;script&gt;x&lt;/script&gt;</title>" in html


# ====================================================================== BibTeX 转义

def test_synthesized_bibtex_cannot_break_out_of_fields():
    from src.scholar.library_ops import _synthesize_bibtex_entry, _scan_bib_blocks
    bib = _synthesize_bibtex_entry({
        "citekey": "evil, key}",
        "title": "Closing} @misc{inject, title={pwn",
        "url": "https://x.org/a%20b",
        "doi": "10.1/{x}",
    })
    assert bib.startswith("@misc{evilkey,\n")
    assert "title = {Closing\\} @misc\\{inject, title=\\{pwn}" in bib
    assert "url = {https://x.org/a\\%20b}" in bib
    assert "doi = {10.1/\\{x\\}}" in bib
    assert list(_scan_bib_blocks(bib)) == ["evilkey"]


# ====================================================================== 稿件引用检查

def _cites_fixture(nd: Path):
    nd.mkdir(parents=True, exist_ok=True)
    papers = [
        {"citekey": "ok2024A", "dedup_key": "doi:1", "month": "2026-01", "duplicate_of": None},
        {"citekey": "ret2023B", "dedup_key": "doi:2", "month": "2026-01", "retracted": True},
        {"citekey": "dup2024C", "dedup_key": "doi:1", "month": "2026-02",
         "duplicate_of": "doi:1@2026-01"},
        {"citekey": "mute2022D", "dedup_key": "doi:3", "month": "2026-01"},
        {"citekey": "arch2021E", "dedup_key": "doi:4", "month": "2026-01"},
    ]
    (nd / "literature_index.json").write_text(json.dumps({"papers": papers}), encoding="utf-8")
    (nd / "paper_meta.json").write_text(json.dumps({"version": 1, "papers": {
        "mute2022D": {"status": "muted"}, "arch2021E": {"status": "archived"}}}), encoding="utf-8")


def test_check_manuscript_cites_classifies_keys(tmp_path):
    from src.scholar import library_ops as LO
    nd = tmp_path / "notes"
    _cites_fixture(nd)
    md = tmp_path / "draft.md"
    md.write_text("见 [@ok2024A; -@dup2024C, p. 3] 与 @mute2022D。联系 me@lab.org；"
                  "另见 \\citep[见][p.~2]{arch2021E, gone2020Z}.", encoding="utf-8")
    tex = tmp_path / "draft.tex"
    tex.write_text("\\cite{ret2023B} \\makeatletter\\@ifnextchar x \\textcite*{ok2024A} \\nocite{*}",
                   encoding="utf-8")
    rep = LO.check_manuscript_cites(nd, [md, tex])
    st = {r["citekey"]: r for r in rep["citations"]}
    assert set(st) == {"ok2024A", "dup2024C", "mute2022D", "arch2021E", "gone2020Z", "ret2023B"}
    assert st["ok2024A"]["status"] == "ok" and st["ok2024A"]["count"] == 2
    assert st["dup2024C"]["status"] == "duplicate" and st["dup2024C"]["keeper"] == "ok2024A"
    assert st["mute2022D"]["status"] == "muted" and st["arch2021E"]["status"] == "archived"
    assert st["gone2020Z"]["status"] == "missing" and st["ret2023B"]["status"] == "retracted"
    assert rep["failed"] is True


def test_check_manuscript_cites_blocks_duplicate_of_retracted_keeper(tmp_path):
    from src.scholar import library_ops as LO
    nd = tmp_path / "notes"
    nd.mkdir(parents=True, exist_ok=True)
    papers = [
        {"citekey": "keep2023R", "dedup_key": "doi:9", "month": "2026-01",
         "duplicate_of": None, "retracted": True},
        {"citekey": "dup2023R", "dedup_key": "doi:9", "month": "2026-02",
         "duplicate_of": "doi:9@2026-01"},
    ]
    (nd / "literature_index.json").write_text(json.dumps({"papers": papers}), encoding="utf-8")
    (nd / "paper_meta.json").write_text(json.dumps({"version": 1, "papers": {}}), encoding="utf-8")
    md = tmp_path / "draft.md"
    md.write_text("[@dup2023R]", encoding="utf-8")
    rep = LO.check_manuscript_cites(nd, [md])
    rec = rep["citations"][0]
    assert rec["status"] == "retracted"
    assert rec["keeper"] == "keep2023R"
    assert rec["via_duplicate"] is True
    assert rep["failed"] is True


def test_check_cites_cli_exit_codes(tmp_path, capsys):
    CLI = _import_script("manage_library")
    nd = tmp_path / "notes"
    _cites_fixture(nd)
    clean = tmp_path / "clean.md"
    clean.write_text("[@ok2024A] [@dup2024C] [@mute2022D]", encoding="utf-8")
    bad = tmp_path / "bad.md"
    bad.write_text("[@gone2020Z]", encoding="utf-8")
    assert CLI.main(["--notes-dir", str(nd), "check-cites", str(clean)]) == 0
    assert CLI.main(["--notes-dir", str(nd), "check-cites", str(bad), "--json"]) == 1
    out = capsys.readouterr().out
    assert json.loads(out[out.index("{"):])["summary"]["missing"] == 1
    assert CLI.main(["--notes-dir", str(nd), "check-cites", str(tmp_path / "nope.md")]) == 2


# ====================================================================== 队列锁 / 周入库单实例锁

def test_queue_lock_serializes_and_persists(tmp_path):
    from src.scholar import confirm as C
    nd = tmp_path / "notes"
    qp = C.queue_path(nd, "2026-10-19")
    qp.parent.mkdir(parents=True)
    qp.write_text(json.dumps({"run_date": "2026-10-19", "items": [
        {"dedup_key": "k1", "state": "keep"}]}), encoding="utf-8")
    done = []
    with C._queue_lock(nd):
        th = threading.Thread(target=lambda: done.append(C.mark_ingested(nd, "2026-10-19")))
        th.start()
        time.sleep(0.3)
        assert done == [], "持锁期间另一个写者必须等待"
    th.join(5)
    assert done == [1]
    assert (C.pending_dir(nd) / C.LOCK_FILE).exists(), "锁文件常驻，不删除"


def test_weekly_ingest_lock_is_exclusive(tmp_path):
    m = _import_script("ingest_notes")
    first = m._acquire_ingest_lock(tmp_path)
    assert first is not None
    assert m._acquire_ingest_lock(tmp_path) is None
    first.close()
    again = m._acquire_ingest_lock(tmp_path)
    assert again is not None
    again.close()
    assert (tmp_path / "_pending" / m.INGEST_LOCK_FILE).exists()


# ====================================================================== 入库退出码与标记

def _seg(title, doi):
    from src.scholar.schema import (DigestStatus, FilterDecision, PaperField, PaperMetadata,
                                    PaperSegment)
    meta = PaperMetadata(paper_id="p1", title=title, authors=["A B"], doi=doi,
                         field=PaperField.OTHER, source_type="gmail")
    seg = PaperSegment(segment_id=1, paper_id="p1", original_abstract="abs", metadata=meta,
                       status=DigestStatus.COMPLETED, priority_score=0.5)
    seg.filter_decision = FilterDecision(paper_id="p1", title=title, verdict="included",
                                         decision="INCLUDE", stage="llm_judge", reason="r",
                                         one_line="x", bucket=["G"])
    return seg


def _ingest_cli(tmp_path, monkeypatch, gate_status):
    from src.scholar import ingest as ING
    from src.scholar import notes_index as NI
    env = tmp_path / "scholar.env"
    env.write_text("GMAIL__CREDENTIALS_PATH=fake/creds.json\nGMAIL__TOKEN_PATH=fake/token.json\n"
                   "LLM__PROVIDER=gemini\nLLM__GEMINI_API_KEY=FAKE\nLLM__MODEL=fake\n"
                   "PROCESSING__NOTES_DIR={}\n".format(tmp_path / "notes"), encoding="utf-8")
    m = _import_script("ingest_notes")
    seg = _seg("Already In Library", "10.1/dup")
    sent = []
    monkeypatch.setattr(m, "_refresh_index_and_vectors", lambda s: None)
    monkeypatch.setattr(m, "notify", lambda t, x: sent.append(x))
    monkeypatch.setattr(m.ing, "load_digest_segments", lambda *a, **k: [seg])

    def gate(segs, settings, args, since, until, status_out=None):
        if status_out is not None:
            status_out.update(gate_status)
        return list(segs)

    monkeypatch.setattr(m, "_apply_confirm_gate", gate)
    monkeypatch.setattr(NI, "load_seen_keys", lambda *a, **k: {ING.dedup_key(seg.metadata)})
    monkeypatch.delenv("SCHOLAR_NO_CONFIRM", raising=False)
    monkeypatch.setattr(m.sys, "argv", ["ingest", "--config", str(env), "--auto"])
    return m


def test_ingest_all_confirmed_already_in_library_exits_4(tmp_path, monkeypatch):
    m = _ingest_cli(tmp_path, monkeypatch, {"rebuild_failed": 0})
    assert m.main() == 4


def test_ingest_rebuild_failure_is_nonzero_not_4(tmp_path, monkeypatch):
    m = _ingest_cli(tmp_path, monkeypatch, {"rebuild_failed": 1})
    assert m.main() == 1


def test_ingest_refuses_when_another_ingest_holds_lock(tmp_path, monkeypatch):
    m = _ingest_cli(tmp_path, monkeypatch, {"rebuild_failed": 0})
    held = m._acquire_ingest_lock(tmp_path / "notes")
    try:
        assert m.main() == 1
    finally:
        held.close()


def _queue(nd, run_date, items):
    from src.scholar import confirm as C
    qp = C.queue_path(nd, run_date)
    qp.parent.mkdir(parents=True, exist_ok=True)
    qp.write_text(json.dumps({"run_date": run_date, "items": items}), encoding="utf-8")
    return qp


def test_confirm_ingest_exit_4_marks_without_failure(tmp_path):
    from src.scholar import confirm as C
    ci = _import_script("confirm_ingest")
    nd = tmp_path / "notes"
    qp = _queue(nd, "2026-10-19", [{"dedup_key": "k1", "state": "keep"}])
    sent = []
    ci.ingest_confirmed(nd, {"2026-10-19"}, notify=lambda *a: sent.append(a),
                        runner=lambda argv: 4, now=datetime(2026, 10, 20, 10))
    it = json.loads(qp.read_text(encoding="utf-8"))["items"][0]
    assert it["ingested_at"] and not it.get("ingest_attempts") and sent == []
    assert C.keep_run_dates_uningested(nd) == []


def test_confirm_ingest_partial_failure_marks_only_ingested(tmp_path, monkeypatch):
    ci = _import_script("confirm_ingest")
    nd = tmp_path / "notes"
    qp = _queue(nd, "2026-10-19", [{"dedup_key": "in_lib", "state": "keep"},
                                   {"dedup_key": "failed", "state": "keep"}])
    monkeypatch.setattr(ci, "_seen_keys", lambda notes_dir: {"in_lib"})
    ci.ingest_confirmed(nd, {"2026-10-19"}, notify=lambda *a: None,
                        runner=lambda argv: 1, now=datetime(2026, 10, 20, 10))
    items = {i["dedup_key"]: i for i in json.loads(qp.read_text(encoding="utf-8"))["items"]}
    assert items["in_lib"]["ingested_at"] and not items["in_lib"].get("ingest_attempts")
    assert not items["failed"].get("ingested_at") and items["failed"]["ingest_attempts"] == 1


def test_mark_ingested_exclude_keys(tmp_path):
    from src.scholar import confirm as C
    nd = tmp_path / "notes"
    _queue(nd, "2026-10-19", [{"dedup_key": "a", "state": "keep"}, {"dedup_key": "b", "state": "keep"}])
    assert C.mark_ingested(nd, "2026-10-19", exclude_keys={"b"}) == 1


# ====================================================================== S2 带 key 也走重试

def test_get_retry_forwards_headers_and_retries():
    from src.scholar import academic_search as AS
    calls = []

    class _C:
        def get(self, url, params=None, headers=None):
            calls.append(headers)
            return SimpleNamespace(status_code=429 if len(calls) == 1 else 200)

    r = AS._get_retry(_C(), "https://api.semanticscholar.org/x", headers={"x-api-key": "K"},
                      sleep=lambda s: None)
    assert r.status_code == 200 and calls == [{"x-api-key": "K"}, {"x-api-key": "K"}]


def test_get_retry_without_headers_keeps_plain_signature():
    from src.scholar import academic_search as AS

    class _C:
        def get(self, url, params=None):
            return SimpleNamespace(status_code=200)

    assert AS._get_retry(_C(), "u").status_code == 200


# ====================================================================== 未命中缓存随 client 回收

def test_pmcid_miss_cache_released_with_client(monkeypatch):
    from src.scholar import fulltext as FT
    FT.reset_pmcid_cache()

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"resultList": {"result": []}}

    class _Client:
        pass

    monkeypatch.setattr(FT, "polite_get", lambda *a, **k: _Resp())
    c = _Client()
    assert FT.europepmc_pmcid(doi="10.1/x", client=c) is None
    assert ("10.1/x", "") in FT._PMCID_MISS_CACHE[c]
    del c
    gc.collect()
    assert len(FT._PMCID_MISS_CACHE) == 0
    FT.reset_pmcid_cache()


# ====================================================================== 期刊 slug

def test_export_candidates_uses_safe_slug(tmp_path):
    from src.scholar.journal_screen import JournalScreener
    js = JournalScreener.__new__(JournalScreener)
    js.output_dir = tmp_path
    json_path, _ = js.export_candidates({"journal": "J. Am. Med. Inform. Assoc./Open",
                                         "candidates": [], "candidates_count": 0})
    assert json_path.parent == tmp_path
    assert json_path.name == "j_am_med_inform_assoc_open_candidates.json"


# ====================================================================== 前沿雷达失败期刊

def test_frontier_radar_reports_failed_journals(caplog):
    from src.scholar import frontier_radar as FR

    class _Cli:
        def search_pubmed(self, q, **kw):
            if "Lancet" in q:
                raise RuntimeError("HTTP 500")
            return [{"title": "Paper", "doi": "10.1/a", "mesh_terms": ["Sepsis"]}]

    journals = [{"name": "NEJM", "family": "NEJM"}, {"name": "Lancet", "family": "Lancet"}]
    papers = FR.fetch_journal_papers(journals, (date(2026, 12, 1), date(2026, 12, 7)),
                                     client=_Cli(), index_path=Path("/nonexistent/index.json"))
    assert len(papers) == 1 and papers.failed_journals == ["Lancet"]
    report = FR.compute_frontier_report(papers)
    assert report["failed_journals"] == ["Lancet"]
    assert "Lancet" in FR.render_radar_markdown(report)
    assert FR.compute_frontier_report([])["failed_journals"] == []


def test_library_lookup_failure_is_logged(tmp_path):
    from src.scholar import frontier_radar as FR
    p = tmp_path / "literature_index.json"
    p.write_text("{broken", encoding="utf-8")
    with patch.object(FR.logger, "warning") as warn:
        assert FR._load_library_lookup(p) == {}
    assert warn.called


# ====================================================================== 月度回填 sidecar 失败退出码

def test_backfill_sidecar_failure_exits_1(tmp_path, monkeypatch):
    import scripts.backfill_notes as bn
    monkeypatch.chdir(tmp_path)
    nd = tmp_path / "notes"
    nd.mkdir()
    (nd / "literature_index.json").write_text(json.dumps({"papers": []}), encoding="utf-8")
    env = tmp_path / "scholar.env"
    env.write_text("GMAIL__CREDENTIALS_PATH=fake/creds.json\nGMAIL__TOKEN_PATH=fake/token.json\n"
                   "LLM__PROVIDER=gemini\nLLM__GEMINI_API_KEY=FAKE\nLLM__MODEL=fake\n"
                   "PROCESSING__NOTES_DIR={}\n".format(nd), encoding="utf-8")
    monkeypatch.setattr(bn, "run_month", lambda y, m, *a, **k: {
        "month": "{:04d}-{:02d}".format(y, m), "status": "ok", "sidecar_ok": False})
    monkeypatch.setattr(bn, "notify", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["backfill_notes.py", "--since", "2026-06", "--until", "2026-06",
                                      "--no-index", "--config", str(env)])
    with pytest.raises(SystemExit) as ei:
        bn.main()
    assert ei.value.code == 1


# ====================================================================== 英文月名优先

def test_parse_date_prefers_month_name_over_day():
    from src.scholar import translation_server as ts
    assert ts._parse_date("March 5, 2026") == date(2026, 3, 1)
    assert ts._parse_date("12 Feb 2026") == date(2026, 2, 1)
    assert ts._parse_date("2026-07-03") == date(2026, 7, 1)
