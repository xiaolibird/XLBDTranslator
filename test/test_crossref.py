# -*- coding: utf-8 -*-
"""Crossref 元数据增强回归测试：解析 / 标题相似度门槛 / 增强覆盖。全程 mock，不发网络。"""
import httpx
import time

from src.scholar.schema import PaperMetadata
from src.scholar import crossref


_WORK = {
    "DOI": "10.1016/j.landig.2026.101043",
    "title": ["Deception in clinical large language models: an under-recognised safety risk"],
    "author": [
        {"given": "Aakash", "family": "Reddy"},
        {"given": "David T", "family": "Zhu"},
    ],
    "container-title": ["The Lancet Digital Health"],
    "volume": "8", "issue": "2", "page": "e101043",
    "issued": {"date-parts": [[2026, 2, 1]]},
    "URL": "https://doi.org/10.1016/j.landig.2026.101043",
}


def test_title_similarity():
    assert crossref.title_similarity("A B C", "A B C") == 1.0
    assert crossref.title_similarity("A B C D", "X Y Z") == 0.0
    assert 0 < crossref.title_similarity("causal EHR missingness", "EHR missingness graph") < 1


def test_parse_crossref_work():
    p = crossref.parse_crossref_work(_WORK)
    assert p["doi"] == "10.1016/j.landig.2026.101043"
    assert p["authors"] == ["Aakash Reddy", "David T Zhu"]
    assert p["journal"] == "The Lancet Digital Health"
    assert p["publication_date"].year == 2026 and p["publication_date"].month == 2


def test_best_match_accepts_exact_rejects_low():
    title = "Deception in clinical large language models: an under-recognised safety risk"
    # 完全匹配 → 命中
    assert crossref.best_match([_WORK], title) is not None
    # 无关论文（低相似度）→ 拒绝，返回 None（不污染）
    wrong = dict(_WORK, title=["Game Theory Approach to Identifying Deception"],
                 author=[{"given": "Tyler", "family": "Di Maggio"}])
    assert crossref.best_match([wrong], title) is None


def test_crossref_lookup_via_mock():
    def handler(request):
        assert "api.crossref.org" in str(request.url)
        assert "mailto=" in str(request.url)
        return httpx.Response(200, json={"message": {"items": [_WORK]}})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    hit = crossref.crossref_lookup(
        "Deception in clinical large language models: an under-recognised safety risk",
        email="x@y.com", client=client)
    assert hit and hit["doi"] == "10.1016/j.landig.2026.101043"


def test_enrich_metadata_cleans_dirty_authors():
    # 模拟 Scholar 邮件解析出的脏作者 + 缺 DOI
    meta = PaperMetadata(
        paper_id="p1",
        title="Deception in clinical large language models: an under-recognised safety risk",
        authors=["recognised safety riskA Reddy", "DT Zhu"], doi=None)

    def handler(request):
        return httpx.Response(200, json={"message": {"items": [_WORK]}})
    client = httpx.Client(transport=httpx.MockTransport(handler))

    ok = crossref.enrich_metadata(meta, email="x@y.com", client=client)
    assert ok is True
    assert meta.authors == ["Aakash Reddy", "David T Zhu"]  # 脏作者被规范覆盖
    assert meta.doi == "10.1016/j.landig.2026.101043"       # 补上 DOI
    assert meta.journal == "The Lancet Digital Health"


def test_enrich_metadata_no_match_keeps_original():
    """标题对不上时保留原始元数据（宁可漏增强也不误配）。"""
    meta = PaperMetadata(paper_id="p2", title="Totally Unrelated Preprint About Nothing",
                         authors=["Correct Author"], doi=None)

    def handler(request):
        return httpx.Response(200, json={"message": {"items": [_WORK]}})  # 返回无关论文
    client = httpx.Client(transport=httpx.MockTransport(handler))

    ok = crossref.enrich_metadata(meta, email="x@y.com", client=client)
    assert ok is False
    assert meta.authors == ["Correct Author"]  # 未被覆盖
    assert meta.doi is None


def test_crossref_lookup_network_error_returns_none():
    def handler(request):
        raise httpx.ConnectError("boom")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert crossref.crossref_lookup("whatever title here", email="x@y.com", client=client) is None


def test_parse_crossref_work_records_true_date_precision():
    """Crossref 的 date-parts 长度就是真实精度：补出来的月日不能被当成确切出版日。

    date 对象仍补 1（下游 citekey 取年与索引 year 都依赖它非空），
    精度另存 date_precision，只在 CSL/Zotero 产出层截断。
    """
    from src.scholar.crossref import parse_crossref_work
    def work(dp):
        return {"title": ["T"], "author": [{"family": "X", "given": "Y"}],
                "issued": {"date-parts": [dp]}, "DOI": "10.1/x"}

    y = parse_crossref_work(work([2026]))
    assert y["date_precision"] == "year"
    assert y["publication_date"].month == 1 and y["publication_date"].day == 1

    m = parse_crossref_work(work([2026, 5]))
    assert m["date_precision"] == "month"
    assert m["publication_date"].day == 1          # 占位，但精度已如实记录

    d = parse_crossref_work(work([2026, 5, 5]))
    assert d["date_precision"] == "day"


# ---------------- e-locator 期刊：article-number 回退（docs/bugs/2026-09-04-crossref-article-number-lost.md） ----------------

def _work(**kw):
    base = {"title": ["Testing Covariates Effects on Bivariate Reference Regions"],
            "DOI": "10.1002/sim.10308", "container-title": ["Statistics in Medicine"],
            "volume": "44", "issue": "3-4", "issued": {"date-parts": [[2025, 1, 24]]}}
    base.update(kw)
    return base


def test_parse_crossref_work_falls_back_to_article_number():
    from src.scholar.crossref import parse_crossref_work
    assert parse_crossref_work(_work(page=None, **{"article-number": "e10308"}))["pages"] == "e10308"
    # 不一定是纯数字（NAR 的 gkag386），别做 int 校验
    assert parse_crossref_work(_work(**{"article-number": "gkag386"}))["pages"] == "gkag386"


def test_parse_crossref_work_page_wins_over_article_number_and_both_empty_is_none():
    from src.scholar.crossref import parse_crossref_work
    assert parse_crossref_work(_work(page="123-130", **{"article-number": "e1"}))["pages"] == "123-130"
    assert parse_crossref_work(_work(page="", **{"article-number": ""}))["pages"] is None
    assert parse_crossref_work(_work())["pages"] is None


def test_parse_crossref_work_tolerates_non_string_page():
    from src.scholar.crossref import parse_crossref_work
    assert parse_crossref_work(_work(page=7))["pages"] == "7"
    assert parse_crossref_work(_work(**{"article-number": 294}))["pages"] == "294"


def test_repair_references_csl_carries_article_number_as_page():
    import importlib.util
    from src.scholar.paths import REPO_ROOT
    from src.scholar.crossref import parse_crossref_work
    spec = importlib.util.spec_from_file_location("repair_refs_t", REPO_ROOT / "scripts" / "repair_references.py")
    rr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rr)
    item = parse_crossref_work(_work(**{"article-number": "e10308"}))
    csl = rr._csl_from_crossref(item, {"citekey": "ladobaleato2025Testing"})
    assert csl["page"] == "e10308" and csl["id"] == "ladobaleato2025Testing"


def test_parse_crossref_work_cleans_jats_markup_and_wrapped_whitespace():
    # 实测 10.1088/0951-7715/26/2/r69：标题带 <sup> 与排版换行，札记 `##` 标题被劈成三行、
    # 索引切不出该节（xu2012Potential 的 note_line=None）
    from src.scholar.crossref import parse_crossref_work, clean_title
    raw = ("signal-induced Ca\n                    <sup>2+</sup>\n                    oscillation")
    assert parse_crossref_work(_work(title=[raw]))["title"] == "signal-induced Ca2+ oscillation"
    assert clean_title("Levels of CO<sub>2</sub>  in <i>E. coli</i> &amp; soil") == "Levels of CO2 in E. coli & soil"
    assert clean_title("<jats:title>Deep\n learning</jats:title>") == "Deep learning"
    assert clean_title("x < y and a<b") == "x < y and a<b"
    assert clean_title("") == ""


# ---------------- 节流 + 重试 + 按 DOI 精确补全（2026-11-30）----------------

def test_crossref_paces_requests(monkeypatch):
    """进程级节流：同一进程内第二次请求至少距上次 _CR_MIN_INTERVAL。"""
    monkeypatch.setattr(crossref, "_CR_MIN_INTERVAL", 1.1)   # conftest 为提速归零，这里设回
    now = [1000.0]
    slept = []
    monkeypatch.setattr(crossref, "_NOW_FN", lambda: now[0])
    monkeypatch.setattr(crossref, "_SLEEP_FN", lambda w: slept.append(round(w, 3)) or now.__setitem__(0, now[0] + w))
    crossref._CR_LAST[0] = 0.0

    def handler(request):
        return httpx.Response(200, json={"message": {"items": []}})
    client = httpx.Client(transport=httpx.MockTransport(handler))

    crossref.crossref_lookup("first title", client=client)
    crossref.crossref_lookup("second title", client=client)
    # 第一次无需等待；第二次等到最小间隔（容差给 fake clock 的取整）
    assert slept and abs(slept[-1] - crossref._CR_MIN_INTERVAL) < 0.05


def test_crossref_429_retries_then_succeeds(monkeypatch):
    """429 触发退避重试，第二次成功 → 正常返回命中而不是放弃。"""
    monkeypatch.setattr(crossref, "_CR_BACKOFF", 0.0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="slow down")
        return httpx.Response(200, json={"message": {"items": [_WORK]}})
    client = httpx.Client(transport=httpx.MockTransport(handler))

    hit = crossref.crossref_lookup(
        "Deception in clinical large language models: an under-recognised safety risk",
        client=client)
    assert calls["n"] == 2 and hit and hit["doi"] == _WORK["DOI"]


def test_crossref_429_exhausted_returns_none(monkeypatch):
    """重试用尽仍是 429 → 走既有「失败即弃」语义，返回 None。"""
    monkeypatch.setattr(crossref, "_CR_BACKOFF", 0.0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(429, text="slow down")
    client = httpx.Client(transport=httpx.MockTransport(handler))

    assert crossref.crossref_lookup("some title", client=client) is None
    assert calls["n"] == crossref._CR_ATTEMPTS


def test_enrich_metadata_by_doi_applies():
    """DOI 精确补全：标题一致 → 覆盖规范字段。"""
    meta = PaperMetadata(
        paper_id="p3",
        title="Deception in clinical large language models: an under-recognised safety risk",
        authors=["Dirty Author Fragments"], doi="10.1016/j.landig.2026.101043")

    def handler(request):
        assert "/works/10.1016/" in str(request.url)
        return httpx.Response(200, json={"message": _WORK})
    client = httpx.Client(transport=httpx.MockTransport(handler))

    assert crossref.enrich_metadata_by_doi(meta, client=client) == "verified"
    assert meta.authors == ["Aakash Reddy", "David T Zhu"]
    assert meta.journal == "The Lancet Digital Health"


def test_enrich_metadata_by_doi_title_mismatch_rejects():
    """护栏：DOI 指向的论文标题对不上 → 一个字段都不改，返回 False。"""
    meta = PaperMetadata(
        paper_id="p4", title="A completely different local title",
        authors=["Local Author"], doi="10.1016/j.landig.2026.101043")

    def handler(request):
        return httpx.Response(200, json={"message": _WORK})
    client = httpx.Client(transport=httpx.MockTransport(handler))

    assert crossref.enrich_metadata_by_doi(meta, client=client) == "mismatch"
    assert meta.authors == ["Local Author"]          # 未被覆盖
    assert meta.doi == "10.1016/j.landig.2026.101043"  # 也不清（回退与否由调用方决定）


def test_enrich_metadata_by_doi_404_returns_not_found():
    """404 = 不在 Crossref（DataCite 等合法 DOI 即如此），不是可疑证据。"""
    def handler(request):
        return httpx.Response(404, text="not found")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    meta = PaperMetadata(paper_id="p5", title="T", doi="10.9999/nope")
    assert crossref.enrich_metadata_by_doi(meta, client=client) == "not_found"
    assert meta.doi == "10.9999/nope"      # 不清


def test_enrich_metadata_by_doi_network_failure_is_unavailable():
    """网络故障 = 线路问题，不是可疑证据。"""
    def handler(request):
        raise httpx.ConnectError("boom")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    meta = PaperMetadata(paper_id="p6", title="T", doi="10.9999/x")
    assert crossref.enrich_metadata_by_doi(meta, client=client) == "unavailable"
    assert meta.doi == "10.9999/x"


def test_titles_consistent_chinese_not_whitelisted_to_empty():
    """归一化不能只认 ASCII：两个不同的中文标题不能同时抹成空串而放行。"""
    assert not crossref._titles_consistent("甲方法研究", "完全无关论文")
    # 同文（含前缀）仍放行
    assert crossref._titles_consistent("缺失机制的可识别性研究", "缺失机制的可识别性研究")
    assert crossref._titles_consistent("缺失机制的可识别性研究——以跨院队列为例",
                                       "缺失机制的可识别性研究")


def test_titles_consistent_accepts_truncated_prefix():
    """邮件解析的标题常在 100 字符截断：一侧是另一侧前缀 → 视为一致（by-doi 护栏）。"""
    full = ("Reproducibility and variability of visual capillary refill time assessment "
            "by intensive care physicians: comparison with near-infrared spectroscopy")
    truncated = full[:97]
    assert crossref.title_similarity(truncated, full) < crossref._TITLE_MATCH_THRESHOLD  # Jaccard 不达标
    assert crossref._titles_consistent(truncated, full)


def test_titles_consistent_rejects_different_works():
    assert not crossref._titles_consistent("A study of sepsis mortality prediction",
                                           "Genetic algorithm ensemble for drug combinations")


def test_titles_consistent_short_prefix_not_enough():
    """短侧 < 20 字符的前缀命中视为无从确认的巧合 → 不放行。"""
    assert not crossref._titles_consistent("Ma", "Machine learning in the intensive care unit")


def test_crossref_requests_are_serialized_not_just_paced(monkeypatch):
    """R1 敌意审 BLOCKER：只限启动间隔不够——第一个请求还没返回时，
    第二个线程不得进入 client.get()（公共池 concurrency-limit: 1）。"""
    import threading
    monkeypatch.setattr(crossref, "_CR_MIN_INTERVAL", 0.0)   # 隔离「串行」与「间隔」两件事
    inflight = {"cur": 0, "max": 0}
    lock = threading.Lock()
    gate = threading.Event()      # 第一个响应被人为阻塞，直到主线程放行

    def handler(request):
        with lock:
            inflight["cur"] += 1
            inflight["max"] = max(inflight["max"], inflight["cur"])
        if inflight["cur"] == 1:
            first_entered.set()
        gate.wait(timeout=5.0)     # 阻塞到主线程放行（或超时兜底防挂死）
        with lock:
            inflight["cur"] -= 1
        return httpx.Response(200, json={"message": {"items": []}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    first_entered = threading.Event()     # 用事件而非 sleep 推断时序，消除 CI 假绿窗口
    t1 = threading.Thread(target=crossref.crossref_lookup, args=("title one",), kwargs={"client": client})
    t1.start()
    assert first_entered.wait(timeout=5.0)
    t2 = threading.Thread(target=crossref.crossref_lookup, args=("title two",), kwargs={"client": client})
    try:
        t2.start()
        time.sleep(0.1)                # 若只限启动间隔，t2 这时已经进 handler 了
        assert inflight["max"] == 1, "第一个请求在途时第二个不得并发进入"
    finally:
        gate.set()                   # 断言失败也要放行，避免线程挂到超时
        t1.join(timeout=5); t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive()


def test_titles_consistent_empty_title_passes():
    """原始标题为空 = 无从判，放行（不是把非空冲突抹成空）。"""
    assert crossref._titles_consistent("", "Any remote title")
    assert crossref._titles_consistent("Any local title", "")


def test_titles_consistent_punctuation_only_rejects():
    """非空但归一化后不可比（纯标点）→ 保守拒绝，不与空标题混同。"""
    assert not crossref._titles_consistent("？？？", "完全无关的论文标题")


def test_by_doi_url_escapes_reserved_characters():
    """DOI 作为 URL path 段要转义：含 ?/# 的 DOI 不会截断成查询/片段；正常 DOI 不变。"""
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(404)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    crossref.crossref_by_doi("10.1234/foo?bar", client=client)
    assert "%3F" in seen["url"] and "foo?bar" not in seen["url"].split("/works/")[-1]
    crossref.crossref_by_doi("10.1234/foo#bar", client=client)
    assert "%23" in seen["url"]                      # # 也被转义（不截成片段）
    crossref.crossref_by_doi("10.1186/s12882-026-05534-4", client=client)
    assert seen["url"].endswith("/works/10.1186/s12882-026-05534-4")
