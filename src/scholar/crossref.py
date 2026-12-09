# -*- coding: utf-8 -*-
"""
Crossref 标题检索元数据增强。

Scholar 邮件解析出的作者常把标题片段混入作者列表，且普遍缺 DOI。写入 Zotero 前用
标题查 Crossref（`query.bibliographic`），拿回规范作者 + DOI + 期刊卷期，覆盖脏字段。

带标题相似度门槛（token Jaccard），避免匹配到无关论文污染文献库；不达标则保留原始元数据。
公开接口、无需密钥；mailto 礼貌参数走 polite pool。HTTP 与解析分离，便于 mock 测试。
"""
import html
import re
import threading
import time
from datetime import date
from typing import List, Dict, Any, Optional

import httpx

from .schema import PaperMetadata
from .fulltext import ipv4_client
from ..utils.logger import get_logger

logger = get_logger(__name__)

CROSSREF_API = "https://api.crossref.org/works"
# 门槛取高：正确匹配的标题相似度≈1.0，错配普遍≤0.3，鸿沟极大。
# 宁可漏增强（保留原始元数据）也绝不用错误论文覆盖（污染文献库比脏作者更糟）。
_TITLE_MATCH_THRESHOLD = 0.85

# ---- 进程级节流 + 瞬态重试（2026-11-30）-------------------------------------
# Crossref 公共池限额（实测响应头）：x-rate-limit-limit: 1 / x-rate-limit-interval: 1s /
# x-concurrency-limit: 1。旧实现对 api.crossref.org 的请求由 enrich_segments 的 4 个
# worker 背靠背发出、失败即弃，当天周批 41 次请求 21 次被 429，5 篇因此缺 DOI、
# 1 篇被按标题的兜底检索错配成 figshare 数据集 DOI（身份键与全文抓取一路错下去）。
# 现在全部 Crossref 调用（lookup / by_doi）满足两条限额：请求级串行 + 最小间隔；
# 41 篇的周批约多花 45 s，换「不丢元数据、不靠错配兜底」。间隔取 1.1s 略高于
# 公共池 1 req/s（mailto 礼貌池更宽，但按最保守口径走，正确性优先）。
# 串行的实现要点（R1 敌意审 BLOCKER）：只在「启动间隔」上加锁不够——请求在锁外发出，
# 慢请求（单请求超时 30 s）期间下一个 worker 照样并发。故另用 _CR_REQUEST_LOCK 把
# 「节流等待 + client.get()」整个包进锁里，响应返回/异常后才释放；退避睡眠放在请求
# 锁外，免得无谓阻塞其它 worker。_CR_LOCK 只管 _CR_LAST 的读写，不与请求锁嵌套。
_CR_MIN_INTERVAL = 1.1
_CR_LOCK = threading.Lock()          # _CR_LAST 的读写锁（不嵌进请求锁）
_CR_REQUEST_LOCK = threading.Lock()  # 请求级串行：pace+get 同锁
_CR_LAST = [0.0]
_SLEEP_FN = time.sleep            # 测试可替换（fake clock）
_NOW_FN = time.monotonic
_CR_ATTEMPTS = 3                  # 429/5xx/网络瞬态的退避重试次数
_CR_BACKOFF = 2.0                 # 首次退避秒数，指数递增
_CR_TRANSIENT = {429, 500, 502, 503, 504}


def _cr_pace() -> None:
    """进程级节流：在锁内预约发射时间槽，在锁外睡眠等待，避免长睡眠阻塞时间戳计算。"""
    with _CR_LOCK:
        now = _NOW_FN()
        target = max(now, _CR_LAST[0] + _CR_MIN_INTERVAL)
        wait = target - now
        _CR_LAST[0] = target
    if wait > 0:
        _SLEEP_FN(wait)


def _cr_get(client: httpx.Client, url: str, params: Dict[str, Any]) -> httpx.Response:
    """Crossref GET：公共池（无 mailto）严格串行以守 concurrency=1；礼貌池（带 mailto）
    仅预约节流时间槽后在锁外并发请求，锁外做 429/5xx/网络瞬态的退避重试。"""
    resp = None
    polite = bool((params or {}).get("mailto"))
    for i in range(_CR_ATTEMPTS):
        err = None
        try:
            if polite:
                _cr_pace()
                resp = client.get(url, params=params)
            else:
                with _CR_REQUEST_LOCK:
                    _cr_pace()
                    resp = client.get(url, params=params)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            resp = None
            err = e
        # 锁外：退避/判定。请求已结束（或已异常），其它 worker 可以放行。
        if err is not None:
            if i >= _CR_ATTEMPTS - 1:
                raise err
            logger.warning("  Crossref 网络瞬态（{}），退避重试 {}/{}: {}".format(
                type(err).__name__, i + 1, _CR_ATTEMPTS - 1, url.split("/works")[0]))
            _SLEEP_FN(_CR_BACKOFF * (2 ** i))
            continue
        if resp.status_code in _CR_TRANSIENT and i < _CR_ATTEMPTS - 1:
            logger.warning("  Crossref HTTP {}，退避重试 {}/{}: {}".format(
                resp.status_code, i + 1, _CR_ATTEMPTS - 1, url.split("/works")[0]))
            _SLEEP_FN(_CR_BACKOFF * (2 ** i))
            continue
        return resp
    return resp  # 用尽后原样交回（429 会经 raise_for_status 走既有 warning 分支）


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def clean_title(t: str) -> str:
    """Crossref 标题里常夹 JATS 行内标记与排版换行（「Ca\\n  <sup>2+</sup>\\n oscillation」），
    原样写进札记会把 `## 标题` 劈成多行、索引切不出该节。上下标贴合前一个词（Ca2+），
    其余标签剥掉，空白折叠成单空格。"""
    t = t or ""
    t = re.sub(r"\s*<(sup|sub|inf)\b[^>]*>\s*", "", t, flags=re.I)
    t = re.sub(r"\s*</(sup|sub|inf)>", "", t, flags=re.I)
    t = re.sub(r"</?[A-Za-z][\w:.-]*(\s[^<>]*)?/?>", "", t)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def title_similarity(a: str, b: str) -> float:
    """两标题的 token Jaccard 相似度（0-1）。"""
    ta, tb = set(_norm_title(a).split()), set(_norm_title(b).split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def parse_crossref_work(item: Dict[str, Any]) -> Dict[str, Any]:
    """把单条 Crossref work 映射为归一化 dict（纯函数）。"""
    title_list = item.get("title") or []
    title = clean_title(title_list[0]) if title_list else ""

    authors: List[str] = []
    for a in item.get("author") or []:
        given = (a.get("given") or "").strip()
        family = (a.get("family") or "").strip()
        if family and given:
            authors.append(f"{given} {family}")
        elif family:
            authors.append(family)
        elif a.get("name"):
            authors.append(a["name"].strip())

    container = item.get("container-title") or []
    journal = container[0] if container else None

    # 日期：issued（出版日期，非期号 issue） > published-print > published-online
    # date 对象照旧补 1（下游 citekey 取年、索引 year 都依赖它非空），但**原始 date-parts
    # 的长度就是真实精度**，单独记进 date_precision，供 CSL/Zotero 产出层按精度截断。
    pub_date = None
    date_precision = None
    for key in ("issued", "published-print", "published-online", "published"):
        parts = (item.get(key) or {}).get("date-parts") or []
        if parts and parts[0] and parts[0][0]:
            dp = parts[0]
            y = dp[0]
            m = dp[1] if len(dp) >= 2 else 1
            d = dp[2] if len(dp) >= 3 else 1
            try:
                pub_date = date(int(y), int(m or 1), int(d or 1))
                date_precision = ("day" if len(dp) >= 3 else
                                  "month" if len(dp) >= 2 else "year")
            except Exception:
                pub_date = None
                date_precision = None
            if pub_date is not None:
                break

    doi = (item.get("DOI") or "").strip() or None
    return {
        "title": title,
        "authors": authors,
        "journal": journal,
        "doi": doi,
        "volume": (item.get("volume") or "").strip() or None,
        "issue": (item.get("issue") or "").strip() or None,
        # e-locator 期刊（Sci Rep / Nat Commun / npj / BMC / Frontiers / Wiley 的 eNNNNN…）
        # 不发页码，只给 article-number；只读 page 会让书目条目没有任何定位号
        # （全库实测 36 条被丢，见 docs/bugs/2026-09-04-crossref-article-number-lost.md）。
        # 塞进 pages/CSL page 是 CSL 1.0.2 的常见做法，多数样式直接输出。值不一定是
        # 纯数字（gkag386 / e10308），别做 int 校验。
        "pages": (str(item.get("page") or "").strip()
                  or str(item.get("article-number") or "").strip() or None),
        "publication_date": pub_date,
        "date_precision": date_precision,
        "url": item.get("URL") or (f"https://doi.org/{doi}" if doi else None),
    }


def best_match(items: List[Dict[str, Any]], query_title: str,
               threshold: float = _TITLE_MATCH_THRESHOLD) -> Optional[Dict[str, Any]]:
    """从 Crossref 候选里挑标题相似度达标的最佳项（纯函数）。不达标返回 None。"""
    best = None
    best_sim = 0.0
    for it in items:
        parsed = parse_crossref_work(it)
        sim = title_similarity(query_title, parsed["title"])
        if sim > best_sim:
            best_sim, best = sim, parsed
    if best and best_sim >= threshold:
        return best
    return None


def crossref_lookup(
    title: str,
    email: str = "",
    client: Optional[httpx.Client] = None,
    timeout: float = 15.0,
    rows: int = 3,
) -> Optional[Dict[str, Any]]:
    """按标题查 Crossref，返回达标的规范元数据 dict；无匹配/异常返回 None（不抛出）。"""
    if not title or not title.strip():
        return None
    own = client is None
    c = client or ipv4_client(timeout=timeout)
    try:
        params = {"query.bibliographic": title, "rows": rows}
        if email:
            params["mailto"] = email
        resp = _cr_get(c, CROSSREF_API, params)
        resp.raise_for_status()
        items = (resp.json().get("message") or {}).get("items") or []
        return best_match(items, title)
    except Exception as e:
        logger.warning("  ⚠️ Crossref 检索失败（{}）: {}".format((title or "")[:40], e))
        return None
    finally:
        if own:
            try:
                c.close()
            except Exception:
                pass


def crossref_by_doi(
    doi: str,
    email: str = "",
    client: Optional[httpx.Client] = None,
    timeout: float = 15.0,
    status_out: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """按 DOI 直查 Crossref（works/{doi}），返回规范元数据 dict；失败返回 None（不抛出）。

    DOI 是精确标识，无需标题相似度门槛（与 crossref_lookup 的按标题模糊检索不同）。
    `status_out`（可选）回写失败原因："ok" / "not_found"（404）/ "error"（网络、5xx、
    429 重试用尽）。调用方必须区分这两类失败：404 只说明该 DOI 不在 Crossref
    （DataCite 等注册机构的合法 DOI 即如此），"error" 只说明线路有问题——
    都不是「DOI 可疑」的证据（R1 敌意审 MAJOR）。
    DOI 作为 URL path 段要转义：suffix 合法地含 ? # 等字符（DOI 规范允许），
    直接拼接会被当成查询/片段截断。
    """
    from urllib.parse import quote
    doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", (doi or "").strip(), flags=re.IGNORECASE).strip("/")
    if not doi:
        return None
    own = client is None
    c = client or ipv4_client(timeout=timeout)
    try:
        params = {"mailto": email} if email else {}
        resp = _cr_get(c, "{}/{}".format(CROSSREF_API, quote(doi, safe="/")), params)
        if resp.status_code == 404:
            if status_out is not None:
                status_out["status"] = "not_found"
            return None
        resp.raise_for_status()
        item = (resp.json() or {}).get("message")
        if status_out is not None:
            status_out["status"] = "ok"
        return parse_crossref_work(item) if item else None
    except Exception as e:
        if status_out is not None:
            status_out["status"] = "error"
        logger.warning("  ⚠️ Crossref DOI 直查失败（{}）: {}".format(doi, e))
        return None
    finally:
        if own:
            try:
                c.close()
            except Exception:
                pass


def _apply_hit(meta: PaperMetadata, hit: Dict[str, Any]) -> None:
    """用 Crossref 规范元数据就地覆盖 meta 的脏/缺字段（enrich_metadata 系列共用）。

    覆盖：authors（规范作者）、doi、journal、volume、issue、pages、publication_date。
    仅在 Crossref 有值时覆盖，避免用空值抹掉已有信息。
    """
    if hit.get("authors"):
        meta.authors = hit["authors"]
    if hit.get("doi") and not meta.doi:
        meta.doi = hit["doi"]
    if hit.get("journal"):
        meta.journal = hit["journal"]
    if hit.get("volume"):
        meta.volume = hit["volume"]
    if hit.get("issue"):
        meta.issue = hit["issue"]
    if hit.get("pages"):
        meta.pages = hit["pages"]
    if hit.get("publication_date") and not meta.publication_date:
        meta.publication_date = hit["publication_date"]
        if hit.get("date_precision"):
            meta.date_precision = hit["date_precision"]


def enrich_metadata(
    meta: PaperMetadata,
    email: str = "",
    client: Optional[httpx.Client] = None,
) -> bool:
    """按标题查 Crossref 并用规范元数据就地覆盖脏/缺字段。返回是否命中增强。"""
    hit = crossref_lookup(meta.title, email=email, client=client)
    if not hit:
        return False
    _apply_hit(meta, hit)
    return True


def _titles_consistent(local: str, remote: str,
                        threshold: float = _TITLE_MATCH_THRESHOLD) -> bool:
    """by-doi 护栏的判据：Jaccard 达标，或一侧标题是另一侧的**前缀**。

    邮件解析的标题常在 100 字符处截断（「…assessment by intensive care physici」），
    与 Crossref 全文标题的 token Jaccard 只有 0.7x——DOI 本就是精确标识，护栏的职责
    只是挡「DOI 指向完全不同的作品」（URL 里抠出的 DOI 截断/错配），不是重做一遍
    标题检索；前缀关系（归一化后、短侧 ≥ 20 字符防巧合）即视为同一篇。
    任一侧为空 = 无从判，放行（调用方拿不到更硬的证据）。
    归一化用 Unicode 感知的字母数字保留（与 _citekey_utils._norm_title 同法）：
    只保留 [a-z0-9] 会把两个完全不同的中文标题同时抹成空串而放行——非空冲突证据
    被主动抹掉（R1 敌意审 MINOR）。
    """
    a = "".join(ch for ch in (local or "").lower() if ch.isalnum())
    b = "".join(ch for ch in (remote or "").lower() if ch.isalnum())
    if not (local or "").strip() or not (remote or "").strip():
        return True                     # 原始标题为空：无从判
    if not a or not b:
        return False                    # 非空但归一化后不可比（如纯标点）：保守拒绝
    if title_similarity(local, remote) >= threshold:
        return True
    if a == b:
        return True                     # 归一后逐字相同：同文（中文标题 Jaccard 为 0 也兜住）
    # 前缀判据的短侧长度分档：ASCII 标题 ≥20 字符防巧合；含 CJK 的标题 ≥10 字即足够长
    # （中文 12 字的「缺失机制的可识别性研究」这类截断前缀不该被英文阈值误拒）。
    has_cjk = any("一" <= ch <= "鿿" for ch in a + b)
    return min(len(a), len(b)) >= (10 if has_cjk else 20) and (a.startswith(b) or b.startswith(a))


def enrich_metadata_by_doi(
    meta: PaperMetadata,
    email: str = "",
    client: Optional[httpx.Client] = None,
) -> str:
    """按 meta.doi 精确查 Crossref（works/{doi}），就地覆盖规范字段；返回四态之一：

    - "verified"   命中且标题护栏通过，字段已覆盖。
    - "mismatch"   命中但 DOI 指向的论文与本地标题明确不符（可疑 DOI）。
    - "not_found"  Crossref 404——该 DOI 不在 Crossref（DataCite 等注册机构的合法
                   DOI 即如此），**不是**可疑证据。
    - "unavailable" 网络/5xx/429 重试用尽——线路问题，**不是**可疑证据。
    后三态都不改 meta 的任何字段（DOI 也不清）；是否回退、是否清除由调用方按态决定
    （enrich 侧：只有 mismatch 才移出 URL 直取的可疑 DOI；not_found/unavailable
    一律保留，R1 敌意审 MAJOR）。
    """
    doi = (meta.doi or "").strip()
    if not doi:
        return "unavailable"
    status: Dict[str, str] = {}
    hit = crossref_by_doi(doi, email=email, client=client, status_out=status)
    if not hit:
        return "not_found" if status.get("status") == "not_found" else "unavailable"
    local_title = (meta.title or "").strip()
    remote_title = (hit.get("title") or "").strip()
    if not _titles_consistent(local_title, remote_title):
        logger.warning(
            "  ⚠️ DOI {} 指向论文的标题与本地不符（{}… vs {}…），不采用，回退标题检索".format(
                doi, local_title[:30], remote_title[:30]))
        return "mismatch"
    _apply_hit(meta, hit)
    return "verified"
