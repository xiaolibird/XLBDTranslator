# -*- coding: utf-8 -*-
"""Zotero 联动（B1）回归测试：item 映射 / citekey 解析 / OA 解析 / 札记生成 / 编排。

全程 mock，不发真实网络请求、不碰真实 Zotero。
"""
import json
from datetime import date

import httpx
import pytest

from src.scholar.schema import PaperMetadata, PaperSegment, FilterDecision, DigestStatus
from src.scholar import zotero_sync, fulltext, notes


# ---------------- 作者名切分 ----------------

def test_split_creator_name_variants():
    assert zotero_sync.split_creator_name("John A. Smith") == {
        "creatorType": "author", "firstName": "John A.", "lastName": "Smith"}
    assert zotero_sync.split_creator_name("Smith, John") == {
        "creatorType": "author", "firstName": "John", "lastName": "Smith"}
    assert zotero_sync.split_creator_name("Cher") == {"creatorType": "author", "lastName": "Cher"}
    # 空名退回单字段，不猜姓氏
    assert "name" in zotero_sync.split_creator_name("")


# ---------------- item 映射 ----------------

def _meta(**kw):
    base = dict(paper_id="pid1", title="A Study of MNAR in EHR", authors=["Jane Q. Public", "Li Ming"])
    base.update(kw)
    return PaperMetadata(**base)


def test_paper_to_zotero_item_journal():
    m = _meta(doi="10.1/abc", journal="npj Digital Medicine", publication_date=date(2025, 3, 1),
              pmid="12345", source_type="pubmed")
    it = zotero_sync.paper_to_zotero_item(m, abstract="abs text")
    assert it["itemType"] == "journalArticle"
    assert it["DOI"] == "10.1/abc"
    assert it["publicationTitle"] == "npj Digital Medicine"
    assert it["abstractNote"] == "abs text"
    # 精度未知的存量条目：日=1 视为占位，只写到月（Zotero date 接受部分日期）
    assert it["date"] == "2025-03"
    assert "PMID: 12345" in it["extra"]
    assert {"tag": "source:pubmed"} in it["tags"]


def test_paper_to_zotero_item_arxiv_preprint():
    m = _meta(doi=None, arxiv_id="2401.12345v1", journal="arXiv", source_type="arxiv")
    it = zotero_sync.paper_to_zotero_item(m)
    assert it["itemType"] == "preprint"
    assert it["repository"] == "arXiv"
    assert it["archiveID"] == "arXiv:2401.12345v1"
    assert "DOI" not in it


def test_paper_to_zotero_item_oa_attachment():
    m = _meta(doi="10.1/abc")
    oa = fulltext.OAResult(oa_status="gold", pdf_url="https://x/y.pdf", source="unpaywall")
    it = zotero_sync.paper_to_zotero_item(m, oa=oa)
    assert it["attachments"][0]["url"] == "https://x/y.pdf"
    assert it["attachments"][0]["mimeType"] == "application/pdf"


def test_decision_tags_from_filter_decision():
    seg = PaperSegment(
        segment_id=1, paper_id="pid1", metadata=_meta(),
        filter_decision=FilterDecision(
            paper_id="pid1", title="t", verdict="included", decision="INCLUDE",
            stage="llm_judge", bucket=["A", "C"], flags=["THREAT"], role="MUST_ENGAGE"),
    )
    tags = zotero_sync.decision_tags(seg)
    assert "decision:INCLUDE" in tags
    assert "bucket:A" in tags and "bucket:C" in tags
    assert "flag:THREAT" in tags
    assert "role:MUST_ENGAGE" in tags
    # 无裁决时空列表
    assert zotero_sync.decision_tags(PaperSegment(segment_id=2, paper_id="p2", metadata=_meta())) == []


# ---------------- citekey 挑选 ----------------

def test_pick_citekey_prefers_doi():
    results = [
        {"DOI": "10.9/other", "title": "Other", "citation-key": "wrong2020"},
        {"DOI": "10.1/ABC", "title": "A Study of MNAR in EHR", "citation-key": "public2025mnar"},
    ]
    assert zotero_sync.pick_citekey(results, "10.1/abc", "A Study of MNAR in EHR") == "public2025mnar"


def test_pick_citekey_title_fallback():
    results = [{"title": "A Study of MNAR in EHR", "citation-key": "public2025mnar"}]
    assert zotero_sync.pick_citekey(results, "", "A Study of MNAR in EHR") == "public2025mnar"


def test_pick_citekey_unique_fallback_requires_title_similarity():
    """唯一结果不再盲取：片段检索常唯一命中库里另一篇同前缀文献，
    盲取会把别人的 citekey 安给新论文（回归：dayan…2021 键被两篇不同论文共用）。"""
    solo = [{"title": "Federated Learning for Predicting Dementia Conversion",
             "citation-key": "dayan2021Fed"}]
    # 标题不近似（另一篇同前缀论文）→ 拒绝
    assert zotero_sync.pick_citekey(
        solo, "", "Federated Learning for Predicting Major Postoperative Complications") is None
    # 无标题可校验 → 拒绝
    assert zotero_sync.pick_citekey([{"citation-key": "solo2024"}], "", None) is None
    # 标题近似（规范化后互相包含，如仅标点/大小写差异）→ 采纳
    assert zotero_sync.pick_citekey(
        solo, "", "federated learning for predicting dementia conversion.") == "dayan2021Fed"
    assert zotero_sync.pick_citekey([], "10.1/x", "t") is None
    # 多结果无匹配 → None（不乱猜）
    two = [{"DOI": "10.a/1", "citation-key": "a"}, {"DOI": "10.b/2", "citation-key": "b"}]
    assert zotero_sync.pick_citekey(two, "10.c/3", "no-match") is None


# ---------------- OA 解析 ----------------

def test_resolve_oa_arxiv_no_network():
    m = _meta(doi=None, arxiv_id="2401.12345v1")
    oa = fulltext.resolve_oa_pdf(m, email="x@y.com")  # arXiv 不走网络
    assert oa.oa_status == "arxiv"
    assert oa.pdf_url == "https://arxiv.org/pdf/2401.12345v1.pdf"


def test_parse_unpaywall_oa_and_closed():
    oa = fulltext.parse_unpaywall({
        "is_oa": True, "oa_status": "green",
        "best_oa_location": {"url_for_pdf": "https://repo/x.pdf", "url": "https://repo/x", "host_type": "repository"},
    })
    assert oa.is_oa and oa.pdf_url == "https://repo/x.pdf" and oa.oa_status == "green"
    closed = fulltext.parse_unpaywall({"is_oa": False, "oa_status": "closed"})
    assert not closed.is_oa and closed.oa_status == "closed"


def test_resolve_oa_unpaywall_via_mock_client():
    def handler(request):
        assert "api.unpaywall.org" in str(request.url)
        assert "email=" in str(request.url)
        return httpx.Response(200, json={
            "is_oa": True, "oa_status": "hybrid",
            "best_oa_location": {"url_for_pdf": "https://p/f.pdf", "url": "https://p"},
        })
    client = httpx.Client(transport=httpx.MockTransport(handler))
    m = _meta(doi="10.1/abc", arxiv_id=None)
    oa = fulltext.resolve_oa_pdf(m, email="x@y.com", client=client)
    assert oa.pdf_url == "https://p/f.pdf"


def test_resolve_oa_no_doi_no_arxiv_is_unknown():
    m = _meta(doi=None, arxiv_id=None)
    assert fulltext.resolve_oa_pdf(m, email="x@y.com").pdf_url is None


# ---------------- 连接器客户端（MockTransport） ----------------

def _connector_client(handler):
    c = zotero_sync.ZoteroConnectorClient()
    c._client = httpx.Client(
        transport=httpx.MockTransport(handler),
        headers=c._client.headers,
    )
    return c


def test_connector_ping_and_save_and_resolve():
    state = {"saved": None}

    def handler(request):
        path = request.url.path
        if path == "/connector/ping":
            return httpx.Response(200, json={"prefs": {}})
        if path == "/connector/saveItems":
            state["saved"] = json.loads(request.content)
            return httpx.Response(201)
        if path == "/better-bibtex/json-rpc":
            return httpx.Response(200, json={"jsonrpc": "2.0", "result": [
                {"DOI": "10.1/abc", "title": "A Study of MNAR in EHR", "citation-key": "public2025mnar"}]})
        return httpx.Response(404)

    c = _connector_client(handler)
    assert c.ping() is True
    assert c.save_items([{"itemType": "journalArticle", "title": "t"}]) == "ok"
    assert state["saved"]["items"][0]["title"] == "t"
    ck = c.resolve_citekey(doi="10.1/abc", title="A Study of MNAR in EHR", retries=1, delay=0)
    assert ck == "public2025mnar"
    c.close()


def test_resolve_citekey_recovers_via_title_fragment():
    """BBT item.search 对 DOI 和长标题常 0 命中，只有短前缀片段命中；
    resolver 必须补发短片段并在结果里按 DOI 精确挑（回归 2026-06 的 5/12 漏解析）。"""
    full = "Early Sepsis Detection Using Heterogeneous Sensor Data: A ML Approach"
    seen = []

    def handler(request):
        if request.url.path != "/better-bibtex/json-rpc":
            return httpx.Response(404)
        term = json.loads(request.content)["params"][0]
        seen.append(term)
        # 只有短片段（<=4 词）才返回命中，模拟 BBT 长短语/DOI 0 命中
        if len(term.split()) <= 4 and term.lower() in full.lower():
            return httpx.Response(200, json={"jsonrpc": "2.0", "result": [
                {"DOI": "10.3390/s26123648", "title": full, "citation-key": "tap2026Early"}]})
        return httpx.Response(200, json={"jsonrpc": "2.0", "result": []})

    c = _connector_client(handler)
    ck = c.resolve_citekey(doi="10.3390/s26123648", title=full, retries=1, delay=0)
    assert ck == "tap2026Early"
    # 确认确实先试了 DOI/全标题（0 命中），再补了短片段
    assert "10.3390/s26123648" in seen and full in seen
    assert any(len(t.split()) <= 4 for t in seen)
    c.close()


def test_connector_ping_false_when_unreachable():
    def handler(request):
        raise httpx.ConnectError("refused")
    c = _connector_client(handler)
    assert c.ping() is False
    c.close()


# ---------------- 编排：sync_segments_to_zotero（注入 fake client） ----------------

class _FakeClient:
    def __init__(self, up=True, citekey="public2025mnar", coll_name="兴趣", targets=None):
        self.up = up
        self.citekey = citekey
        self.coll_name = coll_name
        self.saved_items = None
        self.saved_target = None
        self.targets = targets

    def ping(self):
        return self.up

    def get_selected_collection(self):
        coll = {"libraryName": "我的文库", "name": self.coll_name}
        if self.targets is not None:
            coll["targets"] = self.targets
        return coll

    save_outcome = "ok"     # 三态替身：ok / unfiled / failed（2026-09-04 第 5 轮终审）

    def save_items(self, items, uri="", target=""):
        self.saved_items = items
        self.saved_target = target
        return self.save_outcome

    def resolve_citekey(self, doi=None, title=None, retries=6, delay=0.8):
        return self.citekey if self.saved_items is not None else None

    def close(self):
        pass


def test_sync_segments_orchestration(monkeypatch):
    # OA 解析不走网络：arXiv 直链即可
    seg = PaperSegment(
        segment_id=1, paper_id="pidZ",
        metadata=_meta(doi=None, arxiv_id="2401.99999", journal="arXiv", source_type="arxiv"),
        original_abstract="abs", status=DigestStatus.PENDING,
    )
    fake = _FakeClient(up=True, citekey="ming2024arxiv")
    results = zotero_sync.sync_segments_to_zotero([seg], client=fake, email="x@y.com",
                                                  enrich_crossref=False)
    assert results["pidZ"].saved is True
    assert results["pidZ"].citekey == "ming2024arxiv"
    assert results["pidZ"].oa_status == "arxiv"
    # 传给 Zotero 的 item 带 OA 附件
    assert fake.saved_items[0]["attachments"][0]["url"].endswith("2401.99999.pdf")


def test_sync_require_collection_match_writes(monkeypatch):
    seg = PaperSegment(segment_id=1, paper_id="pidZ",
                       metadata=_meta(doi=None, arxiv_id="2401.99999", source_type="arxiv"),
                       status=DigestStatus.PENDING)
    fake = _FakeClient(coll_name="P4")
    results = zotero_sync.sync_segments_to_zotero([seg], client=fake, email="x@y.com",
                                                  enrich_crossref=False, require_collection="P4")
    assert fake.saved_items is not None  # 分类匹配 → 写入
    assert results["pidZ"].saved is True


def test_sync_require_collection_resolves_target_without_manual_select(monkeypatch):
    """指定分类能在 targets 里解析出 id 时，不必手动选中：直接带 target 写入并自动归类。"""
    seg = PaperSegment(segment_id=1, paper_id="pidZ",
                       metadata=_meta(doi=None, arxiv_id="2401.99999", source_type="arxiv"),
                       status=DigestStatus.PENDING)
    fake = _FakeClient(coll_name="P4",
                       targets=[{"id": "L1", "name": "我的文库"},
                                {"id": "C19", "name": "ScholarDigest"}])
    results = zotero_sync.sync_segments_to_zotero([seg], client=fake, email="x@y.com",
                                                 enrich_crossref=False,
                                                 require_collection="ScholarDigest")
    assert fake.saved_items is not None          # 选中的是 P4 也照写
    assert fake.saved_target == "C19"            # 但带上 ScholarDigest 的 target
    assert results["pidZ"].saved is True


def test_sync_require_collection_mismatch_aborts(monkeypatch):
    seg = PaperSegment(segment_id=1, paper_id="pidZ",
                       metadata=_meta(doi=None, arxiv_id="2401.99999", source_type="arxiv"),
                       status=DigestStatus.PENDING)
    fake = _FakeClient(coll_name="我的文库")  # 选中库根，与要求的 P4 不符
    results = zotero_sync.sync_segments_to_zotero([seg], client=fake, email="x@y.com",
                                                  enrich_crossref=False, require_collection="P4")
    assert fake.saved_items is None       # 拒绝写入
    assert results["pidZ"].saved is False


def test_sync_segments_zotero_down_returns_empty(monkeypatch):
    seg = PaperSegment(segment_id=1, paper_id="pidZ", metadata=_meta(), status=DigestStatus.PENDING)
    fake = _FakeClient(up=False)
    results = zotero_sync.sync_segments_to_zotero([seg], client=fake)
    assert results["pidZ"].saved is False
    assert results["pidZ"].citekey is None


# ---------------- 札记生成 ----------------

def _seg_with_decision():
    return PaperSegment(
        segment_id=1, paper_id="pid1",
        metadata=_meta(doi="10.1/abc", journal="npj Digital Medicine"),
        original_abstract="English abstract", translated_abstract="中文摘要",
        summary="AI 总结要点", filter_decision=FilterDecision(
            paper_id="pid1", title="t", verdict="included", decision="INCLUDE",
            stage="llm_judge", bucket=["A"], flags=["THREAT"], role="MUST_ENGAGE",
            one_line="缺失机制对照证据", confidence=0.82),
    )


def test_build_note_has_pandoc_citation():
    note = notes.build_note(_seg_with_decision(), "public2025mnar", instruction="按方法学归纳")
    assert "[@public2025mnar]" in note
    assert "citekey: \"public2025mnar\"" in note
    assert "INCLUDE" in note and "THREAT" in note
    assert "中文摘要" in note  # 优先译文
    assert "AI 总结要点" in note
    assert "按方法学归纳" in note


def test_build_note_missing_citekey_uses_placeholder():
    note = notes.build_note(_seg_with_decision(), None)
    assert "MISSING-KEY-" in note  # 占位键，导入后可重跑 resolve


def test_build_csl_item():
    csl = notes.build_csl_item(_meta(doi="10.1/abc", journal="npj Digital Medicine",
                                     publication_date=date(2025, 3, 1)), "public2025mnar")
    assert csl["id"] == "public2025mnar"
    assert csl["DOI"] == "10.1/abc"
    # 精度未知（存量）+ 日=1 → 启发式判为月精度，不把占位的 1 号当确切出版日
    assert csl["issued"]["date-parts"] == [[2025, 3]]
    assert csl["author"][0]["family"] == "Public"


def test_build_csl_item_respects_explicit_date_precision():
    """date_precision 是权威，压过启发式：明说 day 就渲染三段，明说 year 就只渲染年。"""
    m = _meta(doi="10.1/abc", publication_date=date(2025, 3, 1))
    m.date_precision = "day"          # 真的是 3 月 1 日出版
    assert notes.build_csl_item(m, "k")["issued"]["date-parts"] == [[2025, 3, 1]]
    assert zotero_sync.paper_to_zotero_item(m)["date"] == "2025-03-01"

    m.date_precision = "year"         # 只知道年（如 pdf-llm 只抽到 year）
    assert notes.build_csl_item(m, "k")["issued"]["date-parts"] == [[2025]]
    assert zotero_sync.paper_to_zotero_item(m)["date"] == "2025"


def test_build_csl_item_heuristic_for_legacy_entries():
    """存量（precision=None）按月日形状倒推：1/1→年、日=1→年月、其余→日。"""
    def parts(d):
        return notes.build_csl_item(_meta(doi="10.1/x", publication_date=d), "k")["issued"]["date-parts"]
    assert parts(date(2026, 1, 1)) == [[2026]]        # 全库 445 条这种占位
    assert parts(date(2026, 5, 1)) == [[2026, 5]]     # PubMed 真月假日
    assert parts(date(2026, 5, 5)) == [[2026, 5, 5]]  # 真实全日期不动


def _seg_with_decision_2():
    return PaperSegment(
        segment_id=2, paper_id="pid2",
        metadata=_meta(paper_id="pid2", title="Second Paper on Missingness",
                       doi="10.2/xyz", authors=["Li Ming"]),
        original_abstract="second abstract", summary="第二篇总结",
        filter_decision=FilterDecision(paper_id="pid2", title="t2", verdict="included",
                                       decision="MAYBE", stage="llm_judge", bucket=["B"]),
    )


def test_write_notes_aggregates_into_single_file(tmp_path):
    """一个时间窗的多篇论文聚合进【一个】md 文件（不是一篇一个文件）。"""
    segs = [_seg_with_decision(), _seg_with_decision_2()]
    citekeys = {"pid1": "public2025mnar", "pid2": "ming2025missing"}
    summary = notes.write_notes(segs, citekeys, out_dir=tmp_path,
                                digest_title="周报 2026-07", filename="digest_test")
    # 只有一个聚合 md
    mds = list(tmp_path.glob("*.md"))
    assert len(mds) == 1
    assert mds[0].name == "digest_test.md"
    text = mds[0].read_text(encoding="utf-8")
    # 两篇都在同一文档，各带引用
    assert "[@public2025mnar]" in text and "[@ming2025missing]" in text
    assert "1. " in text and "2. " in text        # 分节序号（带优先级着色前缀）
    assert "优先级速览" in text                     # 顶部速览表
    assert "🔴" in text or "🟠" in text or "🟢" in text  # 分级着色标记
    assert "周报 2026-07" in text
    assert "::: {#refs}" in text          # 末尾统一参考文献占位
    assert summary["csl_count"] == 2
    assert summary["note_path"].endswith("digest_test.md")


def test_write_notes_missing_citekey_placeholder(tmp_path):
    """未入库（Zotero 无 citekey）→ 正文用占位键、不进 references.json（以 Zotero 为权威源）。"""
    segs = [_seg_with_decision()]
    summary = notes.write_notes(segs, {"pid1": None}, out_dir=tmp_path)
    assert summary["missing_citekey"] == 1
    assert summary["csl_count"] == 0
    text = list(tmp_path.glob("*.md"))[0].read_text(encoding="utf-8")
    assert "MISSING-KEY-" in text


def test_write_notes_counts_missing_citekey(tmp_path):
    segs = [_seg_with_decision()]
    summary = notes.write_notes(segs, {"pid1": None}, out_dir=tmp_path)
    assert summary["missing_citekey"] == 1
    assert summary["csl_count"] == 0  # 无 key 不进 CSL


# ---- translation-server 接线：digest --zotero 与 ingest 共用 resolve_batch（探活/告警/回填） ----

def _ts_wiring(monkeypatch, *, available):
    import src.scholar.translation_server as TS
    import src.utils.notify as NT
    monkeypatch.setattr(TS, "_ALERTED", set())
    monkeypatch.setattr(TS, "is_available", lambda url, timeout=5.0: available)

    def _resolve(meta, base_url=None, client=None):
        if not meta.doi:
            return None
        meta.authors = ["Aakash Reddy", "David T Zhu"]          # 就地回填语义
        return {"itemType": "journalArticle", "title": meta.title, "DOI": meta.doi,
                "creators": [{"firstName": "Aakash", "lastName": "Reddy", "creatorType": "author"}]}
    monkeypatch.setattr(TS, "resolve_and_apply", _resolve)
    sent = []
    monkeypatch.setattr(NT, "notify", lambda title, text: sent.append(text))
    return sent


def test_sync_segments_ts_online_uses_authoritative_item(monkeypatch):
    sent = _ts_wiring(monkeypatch, available=True)
    seg_doi = PaperSegment(segment_id=1, paper_id="pidA", metadata=_meta(doi="10.1/abc"),
                           original_abstract="abs", status=DigestStatus.PENDING)
    seg_none = PaperSegment(segment_id=2, paper_id="pidB",
                            metadata=_meta(doi=None, arxiv_id="2401.99999", source_type="arxiv"),
                            original_abstract="abs", status=DigestStatus.PENDING)
    fake = _FakeClient(up=True)
    zotero_sync.sync_segments_to_zotero([seg_doi, seg_none], client=fake, email="x@y.com",
                                        enrich_crossref=False, translation_server_url="http://ts.local:1969")
    assert seg_doi.metadata.authors == ["Aakash Reddy", "David T Zhu"]
    by_doi = {it.get("DOI"): it for it in fake.saved_items}
    assert by_doi["10.1/abc"]["creators"][0]["lastName"] == "Reddy"   # 权威 item 直接进 Zotero
    assert len(fake.saved_items) == 2                                  # 无标识符的照旧走自建 item
    assert sent == []


def test_sync_segments_ts_offline_alerts_once_and_falls_back(monkeypatch):
    sent = _ts_wiring(monkeypatch, available=False)
    seg = PaperSegment(segment_id=1, paper_id="pidA", metadata=_meta(doi="10.1/abc"),
                       original_abstract="abs", status=DigestStatus.PENDING)
    fake = _FakeClient(up=True)
    results = zotero_sync.sync_segments_to_zotero([seg], client=fake, email="x@y.com",
                                                  enrich_crossref=False,
                                                  translation_server_url="http://ts.local:1969")
    assert results["pidA"].saved is True and len(fake.saved_items) == 1   # 停机不挡写库
    assert "creators" not in fake.saved_items[0] or fake.saved_items[0]["creators"][0].get("lastName") != "Reddy"
    assert len(sent) == 1 and "不在线" in sent[0]


def test_half_success_is_saved_but_unfiled_not_a_write_failure():
    """第 5 轮终审 R5-3.5：updateSession 挪不动分类时，条目**其实已经写进 Zotero 了**。

    第 4 轮把它从 saved=True 改成 saved=False 是为了不让 require_collection 这道防呆
    被静默放宽——但矫枉过正：收尾汇总会打出「写库 0 篇 / citekey 1 篇」这种自相矛盾的行
    （citekey 解析得出来恰恰证明条目在库里），而看见「写库 0 篇」的人最自然的下一步是重跑，
    重跑会写出重复条目。所以拆成两个字段：saved = 在不在库里，filed = 归没归对类。
    """
    def _one(outcome):
        seg = PaperSegment(
            segment_id=1, paper_id="pidZ",
            metadata=_meta(doi=None, arxiv_id="2401.99999", journal="arXiv",
                           source_type="arxiv"),
            original_abstract="abs", status=DigestStatus.PENDING,
        )
        fake = _FakeClient(up=True, citekey="abc2024Foo", coll_name="ScholarDigest")
        fake.save_outcome = outcome
        return zotero_sync.sync_segments_to_zotero(
            [seg], client=fake, email="x@y.com", enrich_crossref=False,
            require_collection="ScholarDigest")["pidZ"]

    r = _one("unfiled")
    assert r.saved is True, "条目已在库里，不能报成没写——否则人会重跑并写出重复条目"
    assert r.filed is False, "但必须让人看见它没归进目标分类"

    r2 = _one("failed")
    assert r2.saved is False and r2.filed is False, "真失败两个都是假"

    r3 = _one("ok")
    assert r3.saved is True and r3.filed is True
