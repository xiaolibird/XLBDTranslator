# -*- coding: utf-8 -*-
"""
学术检索客户端：arXiv Atom API + PubMed E-utilities。

作为 Gmail Scholar Alert 之外的论文来源，把检索式抓取的结果统一映射为 PaperSegment，
注入同一条 筛选→翻译→摘要 流水线。全部使用公开 HTTP 接口，无需密钥；
不依赖 MCP 连接器（launchd headless 下 MCP 可能不可用）。

HTTP 抓取与 XML 解析分离，便于单元测试（解析函数是纯函数，可直接喂样例 XML）。
"""
import hashlib
import os
import re
import time
from datetime import datetime, date, timedelta, timezone
from typing import List, Dict, Any, Mapping, Optional, Tuple
from urllib.parse import quote
from xml.etree import ElementTree as ET

import httpx

from .fulltext import ipv4_client
from .schema import PaperMetadata, PaperSegment, PaperField, DigestStatus
from ..utils.logger import get_logger

logger = get_logger(__name__)

_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"

# 检索请求的瞬态重试参数：arXiv/NCBI 最常见的瞬态故障是 503（高峰期）、429 与超时。
# fulltext.polite_get 只退避 403/429 且绑定宿主熔断（语义是「补抓候选」），检索路径
# 每周 cron 一撞 503 就整源失败、又被 workflow 外层 except 吞成一句 warning——
# 这里补一层轻量重试（2s→6s 两次等待，最多 3 次尝试），5xx/429/超时之外原样返回。
_TRANSIENT_CODES = frozenset({429, 500, 502, 503, 504})
_RETRY_ATTEMPTS = 3
_RETRY_FIRST_DELAY = 2.0
_RETRY_BACKOFF = 3.0
_RETRY_429_FIRST_DELAY = 10.0
_RETRY_429_BACKOFF = 2.0
_RETRY_429_MAX_DELAY = 60.0
_ARXIV_RETRY_ATTEMPTS = 4
# arXiv API 使用条款要求连续请求间隔 ≥3 秒。此前翻页只等 0.5 秒；周度 digest 在 2026-08-24、
# 09-14 两次撞 429（未证实就是这个原因，但先按条款来）。
_ARXIV_PAGE_DELAY = 3.0


def _retry_delay(resp: Optional[httpx.Response], attempt_index: int) -> float:
    """计算瞬态重试退避秒数：429 走更长指数退避并尊重 Retry-After（封顶 60s）。"""
    if resp is not None and getattr(resp, "status_code", None) == 429:
        base = min(
            _RETRY_429_MAX_DELAY,
            _RETRY_429_FIRST_DELAY * (_RETRY_429_BACKOFF ** attempt_index),
        )
    else:
        base = _RETRY_FIRST_DELAY * (_RETRY_BACKOFF ** attempt_index)
    headers = getattr(resp, "headers", None) if resp is not None else None
    if isinstance(headers, Mapping):
        raw_ra = None
        for k, v in headers.items():
            if isinstance(k, str) and k.lower() == "retry-after":
                raw_ra = v
                break
        if raw_ra is not None:
            try:
                parsed = float(str(raw_ra).strip())
                if parsed > 0:
                    return min(_RETRY_429_MAX_DELAY, max(base, parsed))
            except ValueError:
                pass
    return base


def _get_retry(client: httpx.Client, url: str, params: Optional[Dict[str, Any]] = None,
               *, headers: Optional[Dict[str, str]] = None,
               attempts: int = _RETRY_ATTEMPTS, sleep=time.sleep) -> httpx.Response:
    """GET + 瞬态退避重试。429/5xx/超时/连接错误重试到用尽，其余响应原样返回
    （raise_for_status 仍由调用方负责，保持既有异常形状）。sleep 可注入（测试免等）。
    headers 非空时随请求发送（如 S2 的 x-api-key）。"""
    attempts = max(1, attempts)
    extra = {"headers": headers} if headers else {}
    for i in range(attempts):
        try:
            r = client.get(url, params=params, **extra)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            if i >= attempts - 1:
                raise
            logger.warning("  检索请求瞬态失败（{}），退避重试 {}/{}: {}".format(
                type(e).__name__, i + 1, attempts - 1, url.split("?")[0]))
            sleep(_RETRY_FIRST_DELAY * (_RETRY_BACKOFF ** i))
            continue
        if r.status_code in _TRANSIENT_CODES and i < attempts - 1:
            logger.warning("  检索请求 HTTP {}，退避重试 {}/{}: {}".format(
                r.status_code, i + 1, attempts - 1, url.split("?")[0]))
            sleep(_retry_delay(r, i))
            continue
        return r
    return r  # 理论不可达（循环内必 return/raise），给类型检查一个出口


def generate_paper_id(title: str, authors: Optional[List[str]] = None) -> str:
    """按标题与前三位作者生成跨来源一致的论文 ID。"""
    content = (title or "").lower().strip()
    if authors:
        content += '|' + '|'.join(a.lower().strip() for a in authors[:3])
    return hashlib.md5(content.encode('utf-8')).hexdigest()


_generate_paper_id = generate_paper_id


class AcademicSearchClient:
    """arXiv + PubMed 检索客户端。检索式由调用方（配置）给出。"""

    ARXIV_API = "https://export.arxiv.org/api/query"
    EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    EPMC_API = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
    OPENALEX_API = "https://api.openalex.org/works"
    S2_API = "https://api.semanticscholar.org/graph/v1"

    def __init__(self, timeout: float = 20.0, email: str = "", tool: str = "xlbd-scholar-digest"):
        self.email = email
        self.tool = tool
        # 复用 ipv4_client：强制 IPv4（代理 fake-ip 叠加 IPv6 黑洞会静默超时）、跟随 301，
        # 以及进程级 arXiv 节流（超限会被 CDN 按 IP+TLS 指纹罚 406，见 fulltext._arxiv_throttle）。
        self._client = ipv4_client(
            timeout=timeout,
            headers={"User-Agent": f"{tool} (https://github.com/xiaolibird/XLBDTranslator)"},
        )

    def close(self):
        try:
            self._client.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---------------- arXiv ----------------

    def search_arxiv(self, query: str, max_results: int = 25, days: Optional[int] = None,
                     date_range: Optional[Tuple[date, date]] = None,
                     *, sort: str = "date") -> List[Dict[str, Any]]:
        """按检索式抓 arXiv，返回归一化 dict 列表。

        date_range 指定 [start,end] 时把 submittedDate 过滤进检索式并翻页（历史月份在结果深处，
        不能只取首页）；否则沿用 days 客户端裁剪。sort 支持 "date" / "relevance"。
        """
        if max_results <= 0:
            # page=0 时下一行 `max_results // page` 直接 ZeroDivisionError，且会被
            # workflow 外层 except 吞成一句不指名根因的 warning、整段外部检索静默失效。
            # 本仓库 gmail_client 用的恰是「0=不限」惯例，这里明确拒绝该语义防误用。
            logger.warning("arXiv 检索 max_results={} 非法（须 ≥1），返回空".format(max_results))
            return []
        sort_by = "relevance" if sort == "relevance" else "submittedDate"
        q = query
        if date_range:
            s, e = date_range
            q = "({}) AND submittedDate:[{}0000 TO {}2359]".format(
                query, s.strftime("%Y%m%d"), e.strftime("%Y%m%d"))
        items: List[Dict[str, Any]] = []
        page = min(100, max_results)
        max_pages = max_results // page + 2
        start = 0
        pages_fetched = 0
        while len(items) < max_results and pages_fetched < max_pages:
            pages_fetched += 1
            params = {
                "search_query": q, "start": start, "max_results": page,
                "sortBy": sort_by, "sortOrder": "descending",
            }
            resp = _get_retry(self._client, self.ARXIV_API, params=params, attempts=_ARXIV_RETRY_ATTEMPTS)
            resp.raise_for_status()
            batch = self.parse_arxiv(resp.text)
            if not batch:
                break
            items.extend(batch)
            if len(batch) < page:
                break
            start += page
            time.sleep(_ARXIV_PAGE_DELAY)  # arXiv 条款：请求间隔 ≥3 秒
        if pages_fetched >= max_pages:
            logger.warning("arXiv 检索触及最大页数上限 {}（已取 {} 条），可能未取完", max_pages, len(items))
        items = items[:max_results]
        if days is not None and not date_range:
            cutoff = datetime.now(timezone.utc).date() - timedelta(days=days)
            items = [it for it in items if not it.get("published") or it["published"] >= cutoff]
        return items

    @staticmethod
    def parse_arxiv(xml_text: str) -> List[Dict[str, Any]]:
        """解析 arXiv Atom XML 为归一化 dict 列表（纯函数）。"""
        root = ET.fromstring(xml_text)
        results: List[Dict[str, Any]] = []
        for entry in root.findall(f"{_ATOM_NS}entry"):
            title = re.sub(r"\s+", " ", entry.findtext(f"{_ATOM_NS}title") or "").strip()
            summary = (entry.findtext(f"{_ATOM_NS}summary") or "").strip().replace("\n", " ")
            authors = [
                (a.findtext(f"{_ATOM_NS}name") or "").strip()
                for a in entry.findall(f"{_ATOM_NS}author")
            ]
            authors = [a for a in authors if a]
            raw_id = (entry.findtext(f"{_ATOM_NS}id") or "").strip()
            # raw_id 形如 http://arxiv.org/abs/2401.12345v1
            arxiv_id = raw_id.rsplit("/", 1)[-1] if raw_id else None
            doi = entry.findtext(f"{_ARXIV_NS}doi")
            published_raw = entry.findtext(f"{_ATOM_NS}published")
            published = None
            if published_raw:
                try:
                    published = datetime.strptime(published_raw[:10], "%Y-%m-%d").date()
                except ValueError:
                    published = None
            if not title:
                continue
            results.append({
                "source": "arxiv",
                # arXiv 的 published 是完整时间戳，是全库唯一的全精度日期来源
                "date_precision": "day" if published else None,
                "title": title,
                "abstract": summary,
                "authors": authors,
                "journal": "arXiv",
                "doi": doi.strip() if doi else None,
                "arxiv_id": arxiv_id,
                "pmid": None,
                "url": raw_id or (f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else None),
                "published": published,
            })
        return results

    # ---------------- PubMed ----------------

    def search_pubmed(self, query: str, max_results: int = 25, days: Optional[int] = None,
                      date_range: Optional[Tuple[date, date]] = None,
                      *, sort: str = "date", datetype: str = "pdat",
                      api_key: str = "") -> List[Dict[str, Any]]:
        """esearch 取 PMID → efetch 取详情，返回归一化 dict 列表。

        date_range 指定 [start,end] 时用 mindate/maxdate；否则沿用 reldate。
        datetype 支持 "pdat"（发表日）/ "edat"（Entrez 入库日）/ "crdt"（创建日）。
        """
        if max_results <= 0:
            logger.warning("PubMed 检索 max_results={} 非法（须 ≥1），返回空".format(max_results))
            return []
        dt_type = datetype if datetype in ("pdat", "edat", "crdt") else "pdat"
        delay = 0.11 if api_key else 0.34
        ids: List[str] = []
        total_count = 0
        retstart = 0
        while len(ids) < max_results:
            esearch_params: Dict[str, Any] = {
                "db": "pubmed",
                "term": query,
                "retmax": min(10000, max_results - len(ids)),
                "retmode": "json",
                "tool": self.tool,
            }
            if sort == "relevance":
                esearch_params["sort"] = "relevance"
            elif dt_type == "pdat":
                esearch_params["sort"] = "pub_date"
            # dt_type 为 edat/crdt 时省略 sort：NCBI 默认即按 Entrez 入库日降序且零告警
            if retstart:
                esearch_params["retstart"] = retstart
            if self.email:
                esearch_params["email"] = self.email
            if api_key:
                esearch_params["api_key"] = api_key
            if date_range:
                s, e = date_range
                esearch_params["mindate"] = s.strftime("%Y/%m/%d")
                esearch_params["maxdate"] = e.strftime("%Y/%m/%d")
                esearch_params["datetype"] = dt_type
            elif days is not None:
                esearch_params["reldate"] = days
                esearch_params["datetype"] = dt_type

            resp = _get_retry(self._client, f"{self.EUTILS}/esearch.fcgi", params=esearch_params)
            resp.raise_for_status()
            try:
                payload = resp.json()
            except Exception as exc:
                raise RuntimeError("PubMed esearch JSON 解析失败: {}".format(exc)) from exc
            if not isinstance(payload, dict):
                raise RuntimeError("PubMed esearch 响应格式异常: {!r}".format(type(payload).__name__))
            if payload.get("error"):
                raise RuntimeError("PubMed esearch 返回错误: {}".format(payload.get("error")))
            res_obj = payload.get("esearchresult")
            if not isinstance(res_obj, dict):
                raise RuntimeError("PubMed esearch 响应缺少 esearchresult")
            if res_obj.get("ERROR"):
                raise RuntimeError("PubMed esearch 返回错误: {}".format(res_obj.get("ERROR")))
            batch_ids = list(res_obj.get("idlist") or [])
            try:
                total_count = int(res_obj.get("count") or len(batch_ids))
            except (TypeError, ValueError):
                total_count = len(batch_ids)
            if not batch_ids:
                break
            ids.extend(batch_ids)
            retstart += len(batch_ids)
            if retstart >= total_count or len(ids) >= max_results:
                break
            time.sleep(delay)

        ids = ids[:max_results]
        if total_count > len(ids):
            logger.warning("PubMed 命中 {} 篇，受 max_results={} 限制本次仅取 {} 篇（可能截断）",
                           total_count, max_results, len(ids))
        if not ids:
            return []

        # efetch 用 GET 会把 PMID 拼进 URL；大量 PMID（如期刊全量 2500 个）
        # 会触发 414 Request-URI Too Long。按块取，每块最多 200 个 PMID。
        efetch_batch = 200
        items: List[Dict[str, Any]] = []
        for chunk_start in range(0, len(ids), efetch_batch):
            chunk_ids = ids[chunk_start:chunk_start + efetch_batch]
            time.sleep(delay)  # NCBI 礼貌限速（无 key <3 req/s）
            efetch_params: Dict[str, Any] = {
                "db": "pubmed",
                "id": ",".join(chunk_ids),
                "retmode": "xml",
                "tool": self.tool,
            }
            if self.email:
                efetch_params["email"] = self.email
            if api_key:
                efetch_params["api_key"] = api_key
            resp2 = _get_retry(self._client, f"{self.EUTILS}/efetch.fcgi", params=efetch_params)
            resp2.raise_for_status()
            items.extend(self.parse_pubmed(resp2.text))
        return items

    @staticmethod
    def parse_pubmed(xml_text: str) -> List[Dict[str, Any]]:
        """解析 PubMed efetch XML（PubmedArticleSet）为归一化 dict 列表（纯函数）。"""
        root = ET.fromstring(xml_text)
        results: List[Dict[str, Any]] = []
        for art in root.findall(".//PubmedArticle"):
            medline = art.find("MedlineCitation")
            if medline is None:
                continue
            pmid = medline.findtext("PMID")
            article = medline.find("Article")
            if article is None:
                continue
            title_el = article.find("ArticleTitle")
            title = re.sub(r"\s+", " ", "".join(title_el.itertext())).strip() if title_el is not None else ""
            # 摘要可能有多段（结构化）
            abstract_parts = []
            for ab in article.findall("./Abstract/AbstractText"):
                label = ab.get("Label")
                text = "".join(ab.itertext()).strip()
                if text:
                    abstract_parts.append(f"{label}: {text}" if label else text)
            abstract = " ".join(abstract_parts)

            authors = []
            for a in article.findall("./AuthorList/Author"):
                last = a.findtext("LastName")
                fore = a.findtext("ForeName")
                if last:
                    authors.append(f"{fore} {last}".strip() if fore else last)

            journal = article.findtext("./Journal/Title")

            # DOI：ELocationID[@EIdType=doi] 或 ArticleIdList
            doi = None
            for eloc in article.findall("./ELocationID"):
                if eloc.get("EIdType") == "doi":
                    doi = (eloc.text or "").strip()
                    break
            if not doi:
                for aid in art.findall("./PubmedData/ArticleIdList/ArticleId"):
                    if aid.get("IdType") == "doi":
                        doi = (aid.text or "").strip()
                        break

            # 发表日期
            published = None
            date_precision = None
            pubdate = article.find("./Journal/JournalIssue/PubDate")
            if pubdate is not None:
                y = pubdate.findtext("Year")
                raw_m = pubdate.findtext("Month")
                raw_d = pubdate.findtext("Day")
                m = raw_m or "1"
                d = raw_d or "1"
                if y:
                    published = _safe_date(y, m, d)
                    # PubMed 绝大多数只给到 Year+Month，补出来的「1 号」是假的
                    date_precision = ("day" if raw_d else
                                      "month" if raw_m else "year") if published else None
                else:
                    med_date = (pubdate.findtext("MedlineDate") or "").strip()
                    m_year = re.search(r"(\d{4})", med_date)
                    if m_year:
                        published = _safe_date(m_year.group(1), "1", "1")
                        date_precision = "year" if published else None

            pub_types = [
                pt.text.strip()
                for pt in article.findall("./PublicationTypeList/PublicationType")
                if pt.text and pt.text.strip()
            ]
            mesh_terms = [
                dn.text.strip()
                for dn in medline.findall("./MeshHeadingList/MeshHeading/DescriptorName")
                if dn.text and dn.text.strip()
            ]
            issns: List[str] = []
            for el_issn in list(article.findall("./Journal/ISSN")) + list(medline.findall("./MedlineJournalInfo/ISSNLinking")):
                val = (el_issn.text or "").strip()
                if val and val not in issns:
                    issns.append(val)
            journal_abbrev = (medline.findtext("./MedlineJournalInfo/MedlineTA") or "").strip() or None

            if not title:
                continue
            results.append({
                "source": "pubmed",
                "title": title,
                "abstract": abstract,
                "authors": authors,
                "journal": journal,
                "journal_abbrev": journal_abbrev,
                "issns": issns,
                "pub_types": pub_types,
                "mesh_terms": mesh_terms,
                "doi": doi,
                "arxiv_id": None,
                "pmid": pmid,
                "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else None,
                "published": published,
                "date_precision": date_precision,
            })
        return results

    # ---------------- Europe PMC ----------------

    def search_europepmc(
        self,
        query: str,
        max_results: int = 20,
        days: Optional[int] = None,
        date_range: Optional[Tuple[date, date]] = None,
        *,
        preprints_only: bool = False,
        sort: str = "date",
    ) -> List[Dict[str, Any]]:
        """Europe PMC REST 检索（覆盖全文期刊文献与 medRxiv/bioRxiv 预印本 SRC:PPR）。"""
        if max_results <= 0:
            return []
        q = (query or "").strip()
        if not q:
            return []
        if preprints_only and "src:ppr" not in q.lower():
            q = "({}) AND SRC:PPR".format(q)
        win = _resolve_date_window(days, date_range)
        if win is not None:
            s_d, e_d = win
            q = "({}) AND FIRST_PDATE:[{} TO {}]".format(q, s_d.isoformat(), e_d.isoformat())

        sort_param = {"date": "P_PDATE_D desc", "cited": "CITED desc"}.get(sort)
        items: List[Dict[str, Any]] = []
        cursor = "*"
        while len(items) < max_results:
            page_size = min(100, max_results - len(items))
            params: Dict[str, Any] = {
                "query": q,
                "format": "json",
                "resultType": "core",
                "pageSize": page_size,
                "cursorMark": cursor,
            }
            if sort_param:
                params["sort"] = sort_param
            resp = _get_retry(self._client, self.EPMC_API, params=params)
            resp.raise_for_status()
            payload = resp.json()
            rows = ((payload.get("resultList") or {}).get("result") or []) if isinstance(payload, dict) else []
            if not rows:
                break
            for row in rows:
                parsed = _parse_epmc_record(row)
                if parsed:
                    items.append(parsed)
                    if len(items) >= max_results:
                        break
            next_cursor = payload.get("nextCursorMark") if isinstance(payload, dict) else None
            if len(rows) < page_size or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
            time.sleep(0.15)
        return items[:max_results]

    # ---------------- OpenAlex ----------------

    def search_openalex(
        self,
        query: str = "",
        max_results: int = 20,
        days: Optional[int] = None,
        date_range: Optional[Tuple[date, date]] = None,
        *,
        sort: str = "relevance",
        min_citations: Optional[int] = None,
        issns: Optional[List[str]] = None,
        oa_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """OpenAlex Works 检索（支持引文数、ISSN、OA 与主题概念提取）。"""
        if max_results <= 0:
            return []
        q = (query or "").strip()
        if not q and not issns:
            return []

        filters: List[str] = []
        win = _resolve_date_window(days, date_range)
        if win is not None:
            s_d, e_d = win
            filters.append("from_publication_date:{}".format(s_d.isoformat()))
            filters.append("to_publication_date:{}".format(e_d.isoformat()))
        if min_citations is not None and min_citations > 0:
            filters.append("cited_by_count:>{}".format(int(min_citations) - 1))
        if issns:
            clean_issns = [i.strip() for i in issns if i and i.strip()]
            if clean_issns:
                filters.append("primary_location.source.issn:{}".format("|".join(clean_issns)))
        if oa_only:
            filters.append("is_oa:true")

        sort_param = {
            "date": "publication_date:desc",
            "cited": "cited_by_count:desc",
            "relevance": "relevance_score:desc" if q else "publication_date:desc",
        }.get(sort, "publication_date:desc")

        items: List[Dict[str, Any]] = []
        page = 1
        while len(items) < max_results:
            params: Dict[str, Any] = {
                "per-page": min(50, max_results - len(items)),
                "page": page,
                "sort": sort_param,
            }
            if q:
                params["search"] = q
            if filters:
                params["filter"] = ",".join(filters)
            if self.email:
                params["mailto"] = self.email
            resp = _get_retry(self._client, self.OPENALEX_API, params=params)
            resp.raise_for_status()
            payload = resp.json()
            rows = (payload.get("results") or []) if isinstance(payload, dict) else []
            if not rows:
                break
            for row in rows:
                parsed = _parse_openalex_work(row)
                if parsed:
                    items.append(parsed)
                    if len(items) >= max_results:
                        break
            if len(rows) < params["per-page"]:
                break
            page += 1
            time.sleep(0.12)
        return items[:max_results]

    # ---------------- Semantic Scholar ----------------

    def search_s2(
        self,
        query: str,
        max_results: int = 20,
        days: Optional[int] = None,
        date_range: Optional[Tuple[date, date]] = None,
        *,
        min_citations: Optional[int] = None,
        fields_of_study: Optional[List[str]] = None,
        api_key: str = "",
    ) -> List[Dict[str, Any]]:
        """Semantic Scholar Academic Graph 搜索（含 TLDR 与引用数）。"""
        if max_results <= 0 or not (query or "").strip():
            return []
        key = api_key or os.environ.get("S2_API_KEY", "").strip()
        fields = (
            "paperId,externalIds,title,abstract,authors,year,publicationDate,"
            "venue,citationCount,isOpenAccess,openAccessPdf,publicationTypes,tldr,url"
        )
        win = _resolve_date_window(days, date_range)
        items: List[Dict[str, Any]] = []
        offset = 0
        headers = {"x-api-key": key} if key else None
        while len(items) < max_results:
            params: Dict[str, Any] = {
                "query": query.strip(),
                "limit": min(50, max_results - len(items)),
                "offset": offset,
                "fields": fields,
            }
            if min_citations is not None and min_citations > 0:
                params["minCitationCount"] = int(min_citations)
            if fields_of_study:
                params["fieldsOfStudy"] = ",".join(fields_of_study)
            if win is not None:
                params["year"] = "{}-{}".format(win[0].year, win[1].year)

            resp = _get_retry(self._client, f"{self.S2_API}/paper/search", params=params,
                              headers=headers)
            resp.raise_for_status()
            payload = resp.json()
            rows = (payload.get("data") or []) if isinstance(payload, dict) else []
            if not rows:
                break
            for row in rows:
                parsed = _parse_s2_paper(row)
                if parsed:
                    items.append(parsed)
                    if len(items) >= max_results:
                        break
            next_offset = payload.get("next") if isinstance(payload, dict) else None
            if next_offset is None or next_offset <= offset:
                break
            offset = int(next_offset)
            time.sleep(0.2 if key else 1.0)
        return items[:max_results]

    # ---------------- Citation Snowballing ----------------

    def snowball_citations(
        self,
        identifier: str,
        *,
        direction: str = "both",
        max_results: int = 20,
        api_key: str = "",
    ) -> List[Dict[str, Any]]:
        """前向/后向引文滚雪球（OpenAlex 主路 + Semantic Scholar 回退）。"""
        ident = (identifier or "").strip()
        if not ident or max_results <= 0:
            return []
        want_refs = direction in ("refs", "both")
        want_cites = direction in ("cites", "both")
        results: List[Dict[str, Any]] = []

        # 1. OpenAlex
        oa_path = _normalize_oa_work_id(ident)
        oa_work: Optional[Dict[str, Any]] = None
        try:
            params = {"mailto": self.email} if self.email else None
            resp = _get_retry(self._client, f"{self.OPENALEX_API}/{oa_path}", params=params)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and data.get("id"):
                    oa_work = data
        except Exception as e:
            logger.debug("OpenAlex snowball lookup failed for {}: {}".format(ident, e))

        if oa_work is not None:
            if want_refs:
                ref_ids = [
                    str(r).rsplit("/", 1)[-1]
                    for r in (oa_work.get("referenced_works") or [])
                    if r
                ][:max_results]
                for i in range(0, len(ref_ids), 40):
                    chunk = ref_ids[i:i + 40]
                    params = {"filter": "openalex:{}".format("|".join(chunk)), "per-page": len(chunk)}
                    if self.email:
                        params["mailto"] = self.email
                    r_ref = _get_retry(self._client, self.OPENALEX_API, params=params)
                    if r_ref.status_code == 200:
                        for w in (r_ref.json().get("results") or []):
                            parsed = _parse_openalex_work(w)
                            if parsed:
                                parsed["relation"] = "reference"
                                results.append(parsed)
            if want_cites:
                oa_short = str(oa_work["id"]).rsplit("/", 1)[-1]
                params = {
                    "filter": "cites:{}".format(oa_short),
                    "sort": "publication_date:desc",
                    "per-page": min(50, max_results),
                }
                if self.email:
                    params["mailto"] = self.email
                r_cite = _get_retry(self._client, self.OPENALEX_API, params=params)
                if r_cite.status_code == 200:
                    for w in (r_cite.json().get("results") or []):
                        parsed = _parse_openalex_work(w)
                        if parsed:
                            parsed["relation"] = "citation"
                            results.append(parsed)
            if results:
                return deduplicate_items(results)

        # 2. Semantic Scholar fallback
        s2_id = _normalize_s2_paper_id(ident)
        key = api_key or os.environ.get("S2_API_KEY", "").strip()
        headers = {"x-api-key": key} if key else None
        fields = "paperId,externalIds,title,abstract,authors,year,publicationDate,venue,citationCount,isOpenAccess,publicationTypes,url"
        for edge, rel in (("references", "reference"), ("citations", "citation")):
            if edge == "references" and not want_refs:
                continue
            if edge == "citations" and not want_cites:
                continue
            try:
                url = f"{self.S2_API}/paper/{quote(s2_id, safe='/:')}/{edge}"
                params = {"fields": fields, "limit": min(50, max_results)}
                resp = _get_retry(self._client, url, params=params, headers=headers)
                if resp.status_code == 200:
                    for row in (resp.json().get("data") or []):
                        inner = row.get("citedPaper") if edge == "references" else row.get("citingPaper")
                        parsed = _parse_s2_paper(inner or {})
                        if parsed:
                            parsed["relation"] = rel
                            results.append(parsed)
            except Exception as e:
                logger.debug("S2 snowball {} failed for {}: {}".format(edge, ident, e))
        return deduplicate_items(results)


def _resolve_date_window(days: Optional[int], date_range: Optional[Tuple[date, date]]) -> Optional[Tuple[date, date]]:
    if date_range is not None:
        return date_range
    if days is not None and days > 0:
        today = date.today()
        return (today - timedelta(days=int(days)), today)
    return None


def _reconstruct_openalex_abstract(inv_idx: Optional[Dict[str, List[int]]]) -> str:
    if not isinstance(inv_idx, dict) or not inv_idx:
        return ""
    pos_words: List[Tuple[int, str]] = []
    for word, positions in inv_idx.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0:
                pos_words.append((pos, str(word)))
    if not pos_words:
        return ""
    pos_words.sort(key=lambda t: t[0])
    return " ".join(w for _, w in pos_words)


def _parse_iso_date(raw: Optional[str]) -> Tuple[Optional[date], Optional[str]]:
    s = (raw or "").strip()
    if not s:
        return None, None
    s10 = s[:10]
    m_full = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s10)
    if m_full:
        try:
            return date(int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))), "day"
        except ValueError:
            return None, None
    m_ym = re.fullmatch(r"(\d{4})-(\d{2})", s[:7])
    if m_ym:
        try:
            return date(int(m_ym.group(1)), int(m_ym.group(2)), 1), "month"
        except ValueError:
            return None, None
    m_y = re.search(r"\b(\d{4})\b", s)
    if m_y:
        try:
            return date(int(m_y.group(1)), 1, 1), "year"
        except ValueError:
            return None, None
    return None, None


def _canonical_doi(doi: Optional[str]) -> str:
    d = (doi or "").strip().lower()
    d = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", d)
    if d.startswith("doi:"):
        d = d[4:]
    return d.strip().rstrip(".,;)")


def _canonical_arxiv(aid: Optional[str]) -> str:
    a = (aid or "").strip().lower()
    a = re.sub(r"^arxiv:", "", a)
    return re.sub(r"v\d+$", "", a).strip()


def _norm_title_dedup(title: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _parse_epmc_record(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    title = re.sub(r"\s+", " ", str(row.get("title") or "")).strip().rstrip(".")
    if not title:
        return None
    src_code = str(row.get("source") or "").upper()
    is_ppr = src_code == "PPR"
    authors = [
        str(a.get("fullName") or "").strip()
        for a in ((row.get("authorList") or {}).get("author") or [])
        if isinstance(a, dict) and (a.get("fullName") or "").strip()
    ]
    if not authors and row.get("authorString"):
        authors = [a.strip() for a in str(row["authorString"]).split(",") if a.strip()]
    doi = _canonical_doi(row.get("doi")) or None
    pmid = str(row.get("pmid") or "").strip() or None
    pmcid = str(row.get("pmcid") or "").strip() or None
    journal_info = row.get("journalInfo") or {}
    journal_obj = journal_info.get("journal") or {}
    journal = row.get("bookOrReportDetails", {}).get("publisher") if not journal_obj else (journal_obj.get("title") or journal_obj.get("medlineAbbreviation"))
    if not journal:
        journal = row.get("journalTitle") or ("medRxiv/bioRxiv (EuropePMC)" if is_ppr else None)
    issns: List[str] = []
    for k in ("issn", "essn"):
        val = (journal_obj.get(k) or "").strip()
        if val and val not in issns:
            issns.append(val)
    pub_date, prec = _parse_iso_date(row.get("firstPublicationDate") or str(row.get("pubYear") or ""))
    pub_types = [
        str(pt).strip()
        for pt in ((row.get("pubTypeList") or {}).get("pubType") or [])
        if str(pt).strip()
    ]
    mesh_terms = [
        str(m.get("descriptorName") or "").strip()
        for m in ((row.get("meshHeadingList") or {}).get("meshHeading") or [])
        if isinstance(m, dict) and (m.get("descriptorName") or "").strip()
    ]
    url = None
    if doi:
        url = "https://doi.org/{}".format(doi)
    elif pmcid:
        url = "https://europepmc.org/article/PMC/{}".format(pmcid)
    elif pmid:
        url = "https://europepmc.org/article/MED/{}".format(pmid)
    return {
        "source": "europepmc_preprint" if is_ppr else "europepmc",
        "is_preprint": is_ppr,
        "title": title,
        "abstract": re.sub(r"<[^>]+>", " ", str(row.get("abstractText") or "")).strip(),
        "authors": authors,
        "journal": journal,
        "issns": issns,
        "pub_types": pub_types,
        "mesh_terms": mesh_terms,
        "concepts": [],
        "doi": doi,
        "arxiv_id": None,
        "pmid": pmid,
        "pmcid": pmcid,
        "citation_count": int(row.get("citedByCount") or 0),
        "url": url,
        "published": pub_date,
        "date_precision": prec,
    }


def _parse_openalex_work(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    title = re.sub(r"\s+", " ", str(row.get("title") or row.get("display_name") or "")).strip()
    if not title:
        return None
    abstract = _reconstruct_openalex_abstract(row.get("abstract_inverted_index"))
    authors = [
        str((a.get("author") or {}).get("display_name") or "").strip()
        for a in (row.get("authorships") or [])
        if isinstance(a, dict) and ((a.get("author") or {}).get("display_name") or "").strip()
    ]
    ids = row.get("ids") or {}
    doi = _canonical_doi(row.get("doi") or ids.get("doi")) or None
    pmid_raw = str(ids.get("pmid") or "").strip()
    pmid = pmid_raw.rsplit("/", 1)[-1] if pmid_raw else None
    loc = row.get("primary_location") or {}
    src = loc.get("source") or {}
    venue = (src.get("display_name") or "").strip() or None
    issns = [str(x).strip() for x in (src.get("issn") or []) if str(x).strip()]
    pub_date, prec = _parse_iso_date(row.get("publication_date") or str(row.get("publication_year") or ""))
    concepts: List[str] = []
    for c in (row.get("topics") or []) + (row.get("concepts") or []):
        if isinstance(c, dict):
            name = (c.get("display_name") or "").strip()
            if name and name not in concepts:
                concepts.append(name)
    w_type = str(row.get("type") or "").strip().lower()
    is_preprint = (w_type == "preprint") or ("arxiv" in (venue or "").lower()) or ("medrxiv" in (venue or "").lower())
    oa_info = row.get("open_access") or {}
    url = oa_info.get("oa_url") or loc.get("landing_page_url") or (("https://doi.org/{}".format(doi)) if doi else row.get("id"))
    return {
        "source": "openalex",
        "is_preprint": is_preprint,
        "title": title,
        "abstract": abstract,
        "authors": authors,
        "journal": venue,
        "issns": issns,
        "pub_types": [w_type] if w_type else [],
        "mesh_terms": [],
        "concepts": concepts[:12],
        "doi": doi,
        "arxiv_id": None,
        "pmid": pmid,
        "citation_count": int(row.get("cited_by_count") or 0),
        "url": url,
        "published": pub_date,
        "date_precision": prec,
    }


def _parse_s2_paper(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    title = re.sub(r"\s+", " ", str(row.get("title") or "")).strip()
    if not title:
        return None
    ext = row.get("externalIds") or {}
    doi = _canonical_doi(ext.get("DOI")) or None
    arxiv_id = str(ext.get("ArXiv") or "").strip() or None
    pmid = str(ext.get("PubMed") or "").strip() or None
    authors = [
        str(a.get("name") or "").strip()
        for a in (row.get("authors") or [])
        if isinstance(a, dict) and (a.get("name") or "").strip()
    ]
    pub_date, prec = _parse_iso_date(row.get("publicationDate") or str(row.get("year") or ""))
    oa_pdf = (row.get("openAccessPdf") or {}).get("url")
    tldr = (row.get("tldr") or {}).get("text") or ""
    abstract = (row.get("abstract") or "").strip() or tldr
    pub_types = [str(p).strip() for p in (row.get("publicationTypes") or []) if str(p).strip()]
    return {
        "source": "s2",
        "is_preprint": bool(arxiv_id and not row.get("venue")),
        "title": title,
        "abstract": abstract,
        "authors": authors,
        "journal": (row.get("venue") or "").strip() or None,
        "issns": [],
        "pub_types": pub_types,
        "mesh_terms": [],
        "concepts": [],
        "doi": doi,
        "arxiv_id": arxiv_id,
        "pmid": pmid,
        "citation_count": int(row.get("citationCount") or 0),
        "url": oa_pdf or row.get("url") or (("https://doi.org/{}".format(doi)) if doi else None),
        "published": pub_date,
        "date_precision": prec,
    }


def _normalize_oa_work_id(ident: str) -> str:
    s = ident.strip()
    if re.match(r"^W\d+$", s, re.I):
        return s.upper()
    if s.startswith("https://openalex.org/"):
        return s.rsplit("/", 1)[-1]
    doi = _canonical_doi(s)
    if doi.startswith("10."):
        return "https://doi.org/{}".format(doi)
    if s.lower().startswith("pmid:"):
        return "pmid:{}".format(s.split(":", 1)[1].strip())
    if s.lower().startswith("arxiv:"):
        return "arxiv:{}".format(_canonical_arxiv(s))
    return s


def _normalize_s2_paper_id(ident: str) -> str:
    s = ident.strip()
    low = s.lower()
    if low.startswith(("doi:", "arxiv:", "pmid:")):
        prefix, rest = s.split(":", 1)
        if prefix.lower() == "doi":
            return "DOI:{}".format(_canonical_doi(rest))
        if prefix.lower() == "arxiv":
            return "ARXIV:{}".format(_canonical_arxiv(rest))
        return "PMID:{}".format(rest.strip())
    doi = _canonical_doi(s)
    if doi.startswith("10."):
        return "DOI:{}".format(doi)
    return s


def deduplicate_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """跨源去重：DOI > arXiv ID > PMID > 规范化标题（长度 ≥ 12），并合并丰富字段与来源标签。"""
    merged: List[Dict[str, Any]] = []
    by_key: Dict[str, int] = {}

    def _keys_of(it: Dict[str, Any]) -> List[str]:
        ks: List[str] = []
        d = _canonical_doi(it.get("doi"))
        if d:
            ks.append("doi:" + d)
        a = _canonical_arxiv(it.get("arxiv_id"))
        if a:
            ks.append("arxiv:" + a)
        p = str(it.get("pmid") or "").strip()
        if p:
            ks.append("pmid:" + p)
        nt = _norm_title_dedup(it.get("title"))
        if len(nt) >= 12:
            ks.append("title:" + nt)
        return ks

    for raw in items:
        it = dict(raw)
        src = it.get("source") or "unknown"
        it.setdefault("sources", [src])
        keys = _keys_of(it)
        hit_idx: Optional[int] = None
        for k in keys:
            if k in by_key:
                hit_idx = by_key[k]
                break
        if hit_idx is None:
            idx = len(merged)
            merged.append(it)
            for k in keys:
                by_key[k] = idx
            continue

        cur = merged[hit_idx]
        cur_srcs = list(cur.get("sources") or [cur.get("source") or "unknown"])
        for s in (it.get("sources") or [src]):
            if s and s not in cur_srcs:
                cur_srcs.append(s)
        cur["sources"] = cur_srcs

        if len(it.get("abstract") or "") > len(cur.get("abstract") or ""):
            cur["abstract"] = it["abstract"]
        for field in ("doi", "pmid", "arxiv_id", "journal", "url", "published", "date_precision"):
            if not cur.get(field) and it.get(field):
                cur[field] = it[field]
        if not cur.get("authors") and it.get("authors"):
            cur["authors"] = it["authors"]
        cur["citation_count"] = max(int(cur.get("citation_count") or 0), int(it.get("citation_count") or 0))
        for list_field in ("pub_types", "mesh_terms", "concepts", "issns"):
            vals = list(cur.get(list_field) or [])
            for v in (it.get(list_field) or []):
                if v and v not in vals:
                    vals.append(v)
            if vals:
                cur[list_field] = vals
        for k in keys:
            by_key.setdefault(k, hit_idx)
    return merged


_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _safe_date(y: str, m: str, d: str) -> Optional[date]:
    try:
        month = int(m) if m.isdigit() else _MONTHS.get(m[:3].lower(), 1)
        return date(int(y), month, int(d) if d.isdigit() else 1)
    except Exception:
        return None


def item_to_segment(item: Dict[str, Any], segment_id: int) -> PaperSegment:
    """把归一化 dict 映射为 PaperSegment（source_type 标注来源，便于优先级识别预印本）。"""
    authors = item.get("authors") or []
    metadata = PaperMetadata(
        paper_id=generate_paper_id(item.get("title", ""), authors),
        title=item.get("title", ""),
        authors=authors,
        publication_date=item.get("published"),
        date_precision=item.get("date_precision"),
        journal=item.get("journal"),
        doi=item.get("doi"),
        arxiv_id=item.get("arxiv_id"),
        pmid=item.get("pmid"),
        url=item.get("url"),
        field=PaperField.OTHER,
        source_type=item.get("source", "unknown"),
    )
    return PaperSegment(
        segment_id=segment_id,
        paper_id=metadata.paper_id,
        original_abstract=item.get("abstract", ""),
        metadata=metadata,
        status=DigestStatus.PENDING,
    )


def fetch_arxiv_by_id(arxiv_id: str, client: httpx.Client, timeout: float = 20.0) -> Optional[Dict[str, Any]]:
    """按 arxiv_id 精确查 arXiv（id_list），返回归一化 dict；无结果/异常返回 None。

    arxiv_id 是精确标识，无需模糊匹配，作者即权威版。传入的 client 应已强制 IPv4。
    """
    aid = (arxiv_id or "").strip()
    if not aid:
        return None
    aid = re.sub(r"v\d+$", "", aid)  # 去掉版本后缀取最新
    resp = _get_retry(client, AcademicSearchClient.ARXIV_API, params={"id_list": aid})
    resp.raise_for_status()
    items = AcademicSearchClient.parse_arxiv(resp.text)
    return items[0] if items else None


def enrich_from_arxiv(meta, client: httpx.Client) -> bool:
    """用 arXiv 权威元数据就地覆盖 meta 的脏作者（Crossref 未命中的预印本兜底）。返回是否命中。"""
    if not getattr(meta, "arxiv_id", None):
        return False
    try:
        it = fetch_arxiv_by_id(meta.arxiv_id, client)
    except Exception as e:
        logger.warning("  ⚠️ arXiv 补全失败（{}）: {}".format(meta.arxiv_id, e))
        return False
    if not it or not it.get("authors"):
        return False
    meta.authors = it["authors"]
    if it.get("doi") and not meta.doi:
        meta.doi = it["doi"]
    return True


def fetch_pubmed_by_id(doi: str = "", pmid: str = "", *, client: httpx.Client,
                       email: str = "", tool: str = "xlbd-scholar-digest",
                       timeout: float = 20.0) -> Optional[Dict[str, Any]]:
    """按 DOI 或 PMID 精确查 PubMed，返回归一化 dict；无结果/异常返回 None。"""
    pid = (pmid or "").strip()
    if not pid:
        doi = (doi or "").strip()
        if not doi:
            return None
        params = {"db": "pubmed", "term": "{}[AID]".format(doi), "retmode": "json",
                  "retmax": 1, "tool": tool}
        if email:
            params["email"] = email
        resp = _get_retry(client, "{}/esearch.fcgi".format(AcademicSearchClient.EUTILS), params=params)
        resp.raise_for_status()
        ids = (resp.json().get("esearchresult") or {}).get("idlist") or []
        if not ids:
            return None
        pid = ids[0]
        time.sleep(0.34)          # NCBI 礼貌限速（<3 req/s）
    params = {"db": "pubmed", "id": pid, "retmode": "xml", "tool": tool}
    if email:
        params["email"] = email
    resp = _get_retry(client, "{}/efetch.fcgi".format(AcademicSearchClient.EUTILS), params=params)
    resp.raise_for_status()
    items = AcademicSearchClient.parse_pubmed(resp.text)
    return items[0] if items else None


_TRUNCATED_ABS_RE = re.compile(r"(?:^\s*(?:…|\.\.\.)|(?:…|\.\.\.)\s*$)")


def is_truncated_abstract(abstract: Optional[str]) -> bool:
    """判断摘要是否缺失或为前置/末尾带省略号（… / ...）的截断片段。"""
    s = (abstract or "").strip()
    if not s:
        return True
    return bool(_TRUNCATED_ABS_RE.search(s))


def fetch_openalex_abstract_by_doi(doi: str, *, client: httpx.Client,
                                   email: str = "") -> Optional[str]:
    """按 DOI 查 OpenAlex 还原摘要（abstract_inverted_index）；无结果返回 None。"""
    d = (doi or "").strip()
    if not d:
        return None
    params: Dict[str, Any] = {"select": "abstract_inverted_index"}
    if email:
        params["mailto"] = email
    resp = _get_retry(
        client,
        "https://api.openalex.org/works/doi:{}".format(quote(d, safe="/")),
        params=params,
    )
    if resp.status_code != 200:
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    text = _reconstruct_openalex_abstract(payload.get("abstract_inverted_index")).strip()
    return text or None


def enrich_abstract_from_pubmed(meta, abstract: str, client: httpx.Client,
                                email: str = "") -> Optional[str]:
    """缺摘要或摘要截断时去 PubMed 补一份，返回补到的更完整摘要（补不到返回 None）。

    Crossref 极少给摘要、translation-server 又常回 501，Scholar 邮件也常给末尾带 `…` 的
    截断片段，临床医学论文因此会出现「既无 OA 全文、又无完整摘要」的空/薄正文。
    而这些论文几乎都被 PubMed 收录且带结构化摘要，补这一路能救回摘要级精读。
    """
    orig = (abstract or "").strip()
    if not is_truncated_abstract(orig):
        return None
    if not getattr(meta, "doi", None) and not getattr(meta, "pmid", None):
        return None
    try:
        it = fetch_pubmed_by_id(doi=meta.doi or "", pmid=getattr(meta, "pmid", "") or "",
                                client=client, email=email)
    except Exception as e:
        logger.warning("  ⚠️ PubMed 补摘要失败（{}）: {}".format(
            meta.doi or getattr(meta, "pmid", ""), e))
        return None
    if not it:
        return None
    if it.get("pmid") and not getattr(meta, "pmid", None):
        meta.pmid = it["pmid"]
    fetched = (it.get("abstract") or "").strip()
    if not fetched:
        return None
    if orig and (len(fetched) <= len(orig) or is_truncated_abstract(fetched)):
        return None
    return fetched


def enrich_abstract_from_openalex(meta, abstract: str, client: httpx.Client,
                                  email: str = "") -> Optional[str]:
    """PubMed 仍缺摘要或截断时，按 DOI 去 OpenAlex 补一份更完整的摘要。"""
    orig = (abstract or "").strip()
    if not is_truncated_abstract(orig):
        return None
    doi = (getattr(meta, "doi", None) or "").strip()
    if not doi:
        return None
    try:
        fetched = fetch_openalex_abstract_by_doi(doi, client=client, email=email)
    except Exception as e:
        logger.warning("  ⚠️ OpenAlex 补摘要失败（{}）: {}".format(doi, e))
        return None
    if not fetched:
        return None
    if orig and (len(fetched) <= len(orig) or is_truncated_abstract(fetched)):
        return None
    return fetched


def fetch_external_papers(
    arxiv_query: str,
    pubmed_query: str,
    max_results: int,
    days: Optional[int],
    start_segment_id: int,
    email: str = "",
    timeout: float = 20.0,
    date_range: Optional[Tuple[date, date]] = None,
    errors: Optional[List[Tuple[str, str]]] = None,
    *,
    europepmc_query: str = "",
    openalex_query: str = "",
    preprints_query: str = "",
    extra_queries: Optional[Dict[str, List[str]]] = None,
    deduplicate: bool = True,
) -> List[PaperSegment]:
    """抓取多源外部检索结果并转为 PaperSegment（segment_id 从 start_segment_id 连续分配）。"""
    collected: List[Dict[str, Any]] = []

    def _run_queries(src_name: str, queries: List[str], fn) -> None:
        for q in queries:
            if not q:
                continue
            try:
                hits = fn(q)
                logger.info("  {} 检索命中 {} 篇".format(src_name, len(hits)))
                collected.extend(hits)
            except Exception as e:
                logger.warning("  ⚠️ {} 检索失败（跳过）: {}".format(src_name, e))
                if errors is not None:
                    errors.append((src_name, "{}: {}".format(type(e).__name__, str(e)[:200])))

    qmap: Dict[str, List[str]] = {}
    if arxiv_query:
        qmap["arxiv"] = [arxiv_query]
    if pubmed_query:
        qmap["pubmed"] = [pubmed_query]
    if europepmc_query:
        qmap["europepmc"] = [europepmc_query]
    if openalex_query:
        qmap["openalex"] = [openalex_query]
    if preprints_query:
        qmap["preprints"] = [preprints_query]
    if extra_queries:
        for src, qs in extra_queries.items():
            lst = qmap.setdefault(src, [])
            for q in (qs or []):
                if q and q not in lst:
                    lst.append(q)

    with AcademicSearchClient(timeout=timeout, email=email) as client:
        if qmap.get("arxiv"):
            _run_queries(
                "arxiv", qmap["arxiv"],
                lambda q: client.search_arxiv(q, max_results=max_results, days=days, date_range=date_range),
            )
        if qmap.get("pubmed"):
            _run_queries(
                "pubmed", qmap["pubmed"],
                lambda q: client.search_pubmed(q, max_results=max_results, days=days, date_range=date_range),
            )
        if qmap.get("europepmc"):
            _run_queries(
                "europepmc", qmap["europepmc"],
                lambda q: client.search_europepmc(q, max_results=max_results, days=days, date_range=date_range),
            )
        if qmap.get("preprints"):
            _run_queries(
                "preprints", qmap["preprints"],
                lambda q: client.search_europepmc(q, max_results=max_results, days=days, date_range=date_range, preprints_only=True),
            )
        if qmap.get("openalex"):
            _run_queries(
                "openalex", qmap["openalex"],
                lambda q: client.search_openalex(q, max_results=max_results, days=days, date_range=date_range),
            )

    if deduplicate and len(collected) > 1:
        collected = deduplicate_items(collected)

    return [item_to_segment(it, start_segment_id + idx) for idx, it in enumerate(collected)]
