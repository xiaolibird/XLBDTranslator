# -*- coding: utf-8 -*-
"""
手动 PDF 深度精读 ingest：给一个 PDF → 抽全文 + 拉权威元数据 → 分块通读 → CloseReading 草稿。

与流水线 top-N 精读（closereading.close_read_segments）的区别：
  - 全文不截断（pdf_to_text max_chars 调到极大），分块逐块通读后汇总，而非单跳；
  - 输出扩展分节的 CloseReading（研究问题/方法/结果与效应量/图表/局限/联想/逐节要点）；
  - 是 agent（Claude Code）交叉核验的「脚本草稿」——最终稿由 agent 亲读 PDF 后合并。

落盘 bundle（output/scholar_notes/manual/YYYY-MM/<paper_id>.paper.json，status=draft）供 agent 接手。
复用：closereading.pdf_to_text/parse_closeread、crossref.crossref_by_doi/crossref_lookup、
academic_search.fetch_arxiv_by_id、fulltext.ipv4_client、schema.PaperSegment/PaperMetadata。
"""
import hashlib
import json
import re
import threading
# CancelledError 自 py3.8 起继承 BaseException，except Exception 接不住，须显式捕获
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .schema import (
    PaperSegment, PaperMetadata, PaperField, DigestStatus,
    FilterDecision, CloseReading,
)
from .closereading import (
    pdf_to_text, parse_closeread, _pdf_text_with_stats,
    call_llm_with_meta, apply_meta_to_closereading, chunk_models_from_metas, prompt_fingerprint,
    meta_provenance, verify_citable_numbers,
)
from .research_profile import get_contamination_example_terms
from ..utils.logger import get_logger
from ..utils.json_tools import strip_code_fences as _strip_json
# 容错解析收敛到 json_tools（此前本文件自持一份，而同文件的 extract_abstract 却没用上，
# 2026-08-17 Qiao 那篇的摘要就是这么丢的）。保留 _loads_lenient 别名不动既有调用与测试。
from ..utils.json_tools import loads_lenient as _loads_lenient

logger = get_logger(__name__)

BUNDLE_SCHEMA_VERSION = 1
BUNDLE_SUFFIX = ".paper.json"

# DOI：10.xxxx/yyyy，末尾常粘标点/括号，剥掉
_DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\"<>]+", re.I)
# arXiv id：2401.12345(v2) 或旧式 math.GT/0309136
_ARXIV_RE = re.compile(r"\b(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})\b")
_ARXIV_CTX = re.compile(r"arxiv", re.I)


def _generate_paper_id(title: str, authors: Optional[List[str]] = None) -> str:
    """与 academic_search._generate_paper_id 一致（title + 前3作者 md5），保证跨模块同一篇同 id。"""
    content = (title or "").lower().strip()
    if authors:
        content += '|' + '|'.join(a.lower().strip() for a in authors[:3])
    return hashlib.md5(content.encode('utf-8')).hexdigest()


# ---------------- PDF 文本 + 标识符抽取 ----------------

def extract_pdf_text(path: Path, max_chars: int = 1_000_000) -> str:
    """抽 PDF 全文纯文本（默认上限极大 ≈ 不截断）。复用 closereading.pdf_to_text。"""
    return pdf_to_text(Path(path), max_chars=max_chars)


def extract_pdf_text_with_stats(path: Path, max_chars: int = 1_000_000):
    """同 extract_pdf_text，但一并返回原始字符数：(text, raw_chars)。

    「默认上限极大 ≈ 不截断」这句话对论文成立，对书**不成立**：本库实测密度约
    2.4k 字符/页，462 页的 Little & Rubin ≈ 1.13M、726 页的 JAMA ≈ 1.75M，
    后者会被静默砍掉 43%。丢弃 raw_chars 就等于丢掉唯一能发现这件事的信号，
    故调用方一律改走这个签名并把 truncated 落进 draft。
    """
    return _pdf_text_with_stats(Path(path), max_chars=max_chars)


def pdf_page_count(path: Path) -> Optional[int]:
    """PDF 页数；读不出返回 None。

    这个数必须传给 agent：亲读协议是「20 页窗口读到尾」，agent 不知道总页数就无从判断
    自己有没有读完。实际踩过——只读到 12 页就认定草稿引用的 Table 15/21/24 是编造的，
    而那些表在第 13 页之后的附录里，每个数都对（PDF 共 31 页）。
    """
    try:
        import fitz  # PyMuPDF
        with fitz.open(str(path)) as doc:
            return doc.page_count
    except Exception as e:
        logger.warning("  ⚠️ 读取 PDF 页数失败: {}".format(e))
        return None


def read_windows(n_pages: Optional[int], size: int = 20) -> List[Tuple[int, int]]:
    """把总页数切成 agent 亲读用的 [(起页, 止页)] 窗口（1-based 闭区间）。"""
    if not n_pages or n_pages < 1:
        return []
    return [(s, min(s + size - 1, n_pages)) for s in range(1, n_pages + 1, size)]


def _clean_doi(raw: str) -> str:
    d = (raw or "").strip().rstrip(").,;")
    # 去掉误粘的尾随标记（如 doi 后跟 "Received"）
    return d


# PDF 抽文常把 DOI 与紧邻正文粘连（无空格换行），如
# "10.1177/09622802231165001development of ..."。真 DOI 后缀也可能含字母，
# 故不硬猜边界：生成候选让 Crossref 当裁判（见 resolve_metadata）。
_DOI_GLUE_RE = re.compile(r"(?<=\d)[A-Za-z][A-Za-z\-]*$")


def doi_candidates(raw: str) -> List[str]:
    """由抽取到的 DOI 原串生成候选（原样优先，其次剥去数字后粘连的字母尾）。"""
    d = _clean_doi(raw)
    if not d:
        return []
    out = [d]
    trimmed = _DOI_GLUE_RE.sub("", d).rstrip("-.")
    if trimmed and trimmed != d and re.match(r"^10\.\d{4,9}/\S+$", trimmed):
        out.append(trimmed)
    return out


def extract_pdf_ids(path: Path, first_pages_text: str = "") -> Dict[str, Optional[str]]:
    """从 fitz metadata + 前几页文本提取 doi / arxiv_id / 标题候选。任何缺失为 None。"""
    ids: Dict[str, Optional[str]] = {"doi": None, "arxiv_id": None, "title": None}
    meta_title = None
    try:
        import fitz  # PyMuPDF
        with fitz.open(str(path)) as doc:
            meta_title = (doc.metadata or {}).get("title") or None
            if not first_pages_text:
                parts = []
                for pi, page in enumerate(doc):
                    if pi >= 3:
                        break
                    parts.append(page.get_text("text") or "")
                first_pages_text = "\n".join(parts)
    except Exception as e:
        logger.warning("  ⚠️ 读取 PDF metadata 失败: {}".format(e))

    text = first_pages_text or ""
    dm = _DOI_RE.search(text)
    if dm:
        ids["doi"] = _clean_doi(dm.group(0))
    # arXiv：优先 "arXiv:" 上下文附近的 id，避免误抓正文里的数字
    for m in _ARXIV_RE.finditer(text):
        window = text[max(0, m.start() - 12):m.start()]
        if _ARXIV_CTX.search(window):
            ids["arxiv_id"] = m.group(1)
            break
    title = (meta_title or "").strip()
    if not title:
        # 兜底：首页第一段较长的非全大写行作为标题候选
        for line in text.splitlines():
            s = line.strip()
            if len(s) >= 20 and not s.isupper() and "@" not in s:
                title = s
                break
    ids["title"] = title or None
    return ids


# ---------------- 元数据权威链 ----------------

_META_EXTRACT_PROMPT = """从下面这篇论文的首页文本抽取书目元数据，只输出 JSON：
{{
  "title": "论文完整标题",
  "authors": ["First Last", ...],
  "journal": "期刊或会议名（无则空串）",
  "year": 2024,
  "abstract": "英文摘要原文（无则空串）"
}}

首页文本：
{text}"""


def _meta_from_crossref(hit: Dict[str, Any]) -> PaperMetadata:
    authors = hit.get("authors") or []
    return PaperMetadata(
        paper_id=_generate_paper_id(hit.get("title", ""), authors),
        title=hit.get("title") or "",
        authors=authors,
        publication_date=hit.get("publication_date"),
        date_precision=hit.get("date_precision"),
        journal=hit.get("journal"),
        doi=hit.get("doi"),
        volume=hit.get("volume"),
        issue=hit.get("issue"),
        pages=hit.get("pages"),
        url=hit.get("url"),
        field=PaperField.OTHER,
        source_type="manual-pdf",
    )


def resolve_metadata(ids: Dict[str, Optional[str]], llm=None, email: str = "",
                     first_pages_text: str = "",
                     title_override: str = "",
                     diag: Optional[Dict[str, Any]] = None) -> Tuple[PaperMetadata, str]:
    """按 DOI→arXiv→标题 Crossref→LLM 首页抽取 的权威链解析元数据。

    返回 (PaperMetadata, metadata_source)。source ∈ crossref-doi/arxiv/crossref-title/pdf-llm/pdf-only。

    diag：可选出参字典。权威链**每一级为什么没走通**（网络/SSL 中断、DOI 查不中、LLM 抽取
    失败）都追加到 `diag["degraded"]`（人读字串列表）。此前这些原因只进 logger.warning，
    批量 ingest 时淹没在几十块通读日志中段，而末尾回执按「来源+作者数」判元数据是否完整，
    一条「作者齐全但 DOI/卷期页全空」的 pdf-llm 记录就这样静默过关（2026-09-03 实测，
    见 docs/bugs/2026-09-03-metadata-degradation-not-flagged.md）。回执据此区分
    「查询失败导致的空」与「本来就没有」。
    """
    from .crossref import crossref_by_doi, crossref_lookup
    from .fulltext import ipv4_client

    def _degraded(msg: str) -> None:
        if diag is not None:
            diag.setdefault("degraded", []).append(msg)

    doi = ids.get("doi")
    arxiv_id = ids.get("arxiv_id")
    title = (title_override or ids.get("title") or "").strip()

    # 1) DOI 直查（最权威）；PDF 抽文可能把 DOI 与正文粘连 → 候选逐个查，Crossref 命中即真
    if doi:
        cands = doi_candidates(doi)
        for cand in cands:
            hit = crossref_by_doi(cand, email=email)
            if hit:
                meta = _meta_from_crossref(hit)
                if arxiv_id and not meta.arxiv_id:
                    meta.arxiv_id = arxiv_id
                return meta, "crossref-doi"
        _degraded("DOI 直查 Crossref 未命中（{}）——可能是网络不通或 PDF 里的 DOI 串抽错"
                  .format(" / ".join(cands[:3])))
        if len(cands) > 1:
            # 检出粘连但无一被 Crossref 证实 → 该串不可信，别污染下游元数据。
            # 无粘连迹象时保留原值（此处查不中多半只是网络不通）。
            doi = None

    # 2) arXiv 精确查
    if arxiv_id:
        try:
            from .academic_search import fetch_arxiv_by_id
            with ipv4_client(timeout=20) as xc:
                it = fetch_arxiv_by_id(arxiv_id, xc)
            if not it:
                _degraded("arXiv 精确查无结果（{}）".format(arxiv_id))
            if it:
                meta = PaperMetadata(
                    paper_id=_generate_paper_id(it.get("title", ""), it.get("authors")),
                    title=it.get("title") or "",
                    authors=it.get("authors") or [],
                    publication_date=it.get("published"),
                    date_precision=it.get("date_precision"),
                    journal=it.get("journal"),
                    doi=it.get("doi") or doi,
                    arxiv_id=arxiv_id,
                    url=it.get("url"),
                    field=PaperField.OTHER,
                    source_type="manual-pdf",
                )
                return meta, "arxiv"
        except Exception as e:
            logger.warning("  ⚠️ arXiv 精确查失败（{}）: {}".format(arxiv_id, e))
            _degraded("arXiv 精确查失败（{}）: {}".format(arxiv_id, str(e)[:160]))

    # 3) 标题查 Crossref（内建 0.85 相似度门槛）
    if title:
        hit = crossref_lookup(title, email=email)
        if hit:
            meta = _meta_from_crossref(hit)
            if arxiv_id and not meta.arxiv_id:
                meta.arxiv_id = arxiv_id
            return meta, "crossref-title"
        # crossref_lookup 自己吞异常返回 None：网络中断与「库里没有」在此同形，只能一并记为退化
        _degraded("标题查 Crossref 未命中（{}）——可能是网络不通或标题不规范".format(title[:60]))

    # 4) LLM 从首页抽（全 miss 降级）
    if llm is not None and first_pages_text.strip():
        try:
            resp = llm.call(_META_EXTRACT_PROMPT.format(text=first_pages_text[:8000]),
                            max_tokens=1024, json_mode=True)
            data = json.loads(_strip_json(resp))
            authors = [a for a in (data.get("authors") or []) if isinstance(a, str)]
            year = data.get("year")
            pub = None
            pub_prec = None
            if isinstance(year, int) and 1900 < year < 2100:
                from datetime import date
                pub = date(year, 1, 1)   # date 必须凑齐三段，1/1 是占位
                pub_prec = "year"        # ……真实精度只到年，记下来给产出层截断
            t = (data.get("title") or title or "").strip()
            # LLM 抽出的标题比「首页第一行够长的行」这种启发式干净得多（后者常抓到页眉、
            # 会议名、作者行）。拿它再查一次 Crossref：命中就能补齐作者/年份/卷期页，
            # 直接避免这篇落成 anon* 兜底键、bibliography 里缺卷期页。
            if t and t.lower() != title.lower():
                try:
                    hit = crossref_lookup(t, email=email)
                except Exception:
                    hit = None
                if hit:
                    meta = _meta_from_crossref(hit)
                    if arxiv_id and not meta.arxiv_id:
                        meta.arxiv_id = arxiv_id
                    return meta, "crossref-title"
                _degraded("LLM 抽出的标题查 Crossref 未命中（{}）".format(t[:60]))
            meta = PaperMetadata(
                paper_id=_generate_paper_id(t, authors),
                title=t, authors=authors,
                publication_date=pub, date_precision=pub_prec,
                journal=(data.get("journal") or None) or None,
                doi=doi, arxiv_id=arxiv_id,
                field=PaperField.OTHER, source_type="manual-pdf",
            )
            return meta, "pdf-llm"
        except Exception as e:
            logger.warning("  ⚠️ LLM 元数据抽取失败: {}".format(e))
            _degraded("LLM 首页元数据抽取失败: {}".format(str(e)[:160]))

    # 5) 兜底：只有 PDF 抓到的零散信息
    meta = PaperMetadata(
        paper_id=_generate_paper_id(title or str(path_hint(ids)), None),
        title=title or "(未知标题)", authors=[],
        doi=doi, arxiv_id=arxiv_id,
        field=PaperField.OTHER, source_type="manual-pdf",
    )
    return meta, "pdf-only"


def path_hint(ids: Dict[str, Optional[str]]) -> str:
    return ids.get("doi") or ids.get("arxiv_id") or ids.get("title") or "unknown"



# ---------------- 摘要抽取 + 翻译 ----------------

_ABSTRACT_PROMPT = """下面是一篇论文的全文前段。抽取它的英文摘要（Abstract），并给出准确的中文翻译。
只输出 JSON：{{"abstract_en": "英文摘要原文", "abstract_zh": "中文翻译"}}
若找不到明确摘要，用引言首段代替。

全文前段：
{text}"""


def extract_abstract(full_text: str, llm) -> Tuple[str, str]:
    """一次 LLM 调用抽英文摘要 + 中文翻译。失败返回 ("","")。"""
    if not full_text.strip() or llm is None:
        return "", ""
    salvaged = False
    try:
        resp = llm.call(_ABSTRACT_PROMPT.format(text=full_text[:6000]),
                        max_tokens=2048, json_mode=True)
        try:
            data = json.loads(_strip_json(resp))
        except json.JSONDecodeError as je:
            data = _loads_lenient(resp)
            if data is None:
                raise
            salvaged = True
            # 抢救是有损的：畸形点之后被丢弃，abstract_zh 可能是半截。必须出声，
            # 否则札记里会静默出现一段截断的中文摘要而无人知道它为何截断。
            logger.warning("  ⚠️ 摘要 JSON 畸形，已抢救前缀（内容可能不完整）: {}".format(je))
        en = (data.get("abstract_en") or "").strip()
        zh = (data.get("abstract_zh") or "").strip()
        if en and not zh:
            # abstract_zh 排在 abstract_en 之后，抢救时最先被削掉。只查 en 会让
            # 「中文摘要静默消失」一路滑到札记渲染层的 `zh or en` 回退，读者看到英文
            # 却不知道为什么。
            # 但**只有走过抢救分支时**这个推断才成立：JSON 完全干净、模型单纯没给译文时
            # 丢掉整条 = 拿一段完好的英文摘要换来「*摘要暂无*」，严格少信息（存量实测
            # 手动精读 md 里 11 处「摘要暂无」）。故按成因分流。
            if salvaged:
                logger.warning("  ⚠️ 摘要抽取只拿到英文、中文为空（抢救削掉了 abstract_zh），按失败处理")
                return "", ""
            logger.warning("  ⚠️ 摘要抽取只拿到英文、中文为空（JSON 完整，模型未给译文）："
                           "保留英文摘要，札记渲染层按 zh or en 回退")
        return en, zh
    except Exception as e:
        logger.warning("  ⚠️ 摘要抽取失败: {}".format(e))
        return "", ""


# ---------------- 分块通读 + 汇总 ----------------

def chunk_text(full_text: str, size: int = 12000, overlap: int = 600) -> List[str]:
    """把全文切成带重叠的块（重叠避免跨块句子断裂丢信息）。"""
    text = full_text or ""
    # overlap >= size 会让 `start = end - overlap` 不前进，while 死循环。今天两个
    # 生产调用点都用默认值够不到，但一行钳位比一个隐式前提便宜。
    size = max(1, size)
    overlap = max(0, min(overlap, size - 1))
    if len(text) <= size:
        return [text] if text.strip() else []
    chunks = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + size, n)
        chunks.append(text[start:end])
        if end >= n:
            break
        start = end - overlap
    return chunks


# 注意：这一步**故意不提供**研究者画像。
# 2026-07 实测教训：画像放在通读 prompt 顶部会形成强锚定，模型把"这段与读者相关"写成
# "原文在讲这个"——65 篇里至少 7 次把原文的 "non-random"/"违反 MAR" 升格成 MNAR，
# 甚至把读者自己的方法构想（"缺失条件依赖结构"）写进论文的方法节。分块通读只做客观抽取，
# 与读者课题的关联留到 _SYNTH_PROMPT 汇总阶段再做，让"复述原文"和"主观联想"在流程上分开。
_CHUNK_PROMPT = """你在逐块通读一篇论文（这是第 {idx}/{total} 块，可能承接上一块）。

请从**这一块文本**里，抽取以下要点，输出 JSON。
硬要求：**只记这一块原文里确有的内容，宁缺勿造**；用原文自己的措辞，
不要把原文的表述换成更强或更专业的同义术语（例如原文写 "non-random" 就记 "non-random"，
不要写成 "MNAR"；原文写"违反某假设"就照记，不要替它归类到某个理论框架）。
**每条方法细节 / 参数 / 数字都要写明属于哪个算例、数据集或实验**（如「Lorenz 3D：λ1=10.0」、
「12D GMM：D=20」）；同一块里出现多个算例时**绝不把 A 实验的设置挂到 B 实验上**，归属不明确的
宁可写「归属未明」。这是汇总阶段最常见的串位来源：数字本身是对的、对象错了，逐个回查数字验不出来。
{{
  "method_details": ["方法/建模/统计细节，带原文关键词或数值依据，并注明所属算例/数据集"],
  "key_numbers": ["关键数字/效应量/样本量/指标，含上下文与所属算例（如 MIMIC 队列：AUC=0.87, n=1200）"],
  "claims": ["作者的结论主张"],
  "limitations": ["局限/威胁/边界条件"]
}}

这一块文本：
{chunk}"""


# ---------------- 确定性抽取：代码 / 数据可得性声明 ----------------
#
# 「Code/Data availability」在版面上紧挨参考文献、离方法节很远，分块通读时它落在最后一块，
# 汇总 LLM 反复把它漏报成「原文未报告」（SKILL 里点名警告过仍复发两次，见
# docs/bugs/2026-09-03-ingest-draft-systematic-errors.md 第 3 类）。靠 prompt 提醒不够，
# 改成确定性 grep：命中的原句直接喂给汇总步，并要求「实验方法」节以它为准。
_AVAIL_KEY_RE = re.compile(
    r"(?i)(?:\b(?:code|data|software|materials?|source\s+code)\b[^.\n]{0,40}?\bavailab(?:le|ility)\b"
    r"|\bavailability\s+of\s+(?:code|data)\b"
    r"|\bpublicly\s+available\b|\bavailable\s+(?:at|from|upon\s+request|on\s+request)\b"
    r"|https?://(?:www\.)?(?:github\.com|gitlab\.com|bitbucket\.org|zenodo\.org|osf\.io"
    r"|figshare\.com|huggingface\.co|codeocean\.com|doi\.org/10\.5281)\S*"
    r"|\b(?:github|gitlab|zenodo|figshare|osf)\.(?:com|org|io)/\S+)")
_AVAIL_WINDOW = 260          # 命中点前后各取多少字符作为「原句」窗口
_AVAIL_MAX_ITEMS = 6
_AVAIL_MAX_LEN = 360
# 强信号：正式的可得性声明（多为独立小节标题）与代码/数据仓库直链。
# 弱信号（`publicly available benchmarks such as MIMIC-III`、`Prior work made their code
# available at …`）在引言/相关工作里成片出现，按出现顺序取前 6 条会把**真正的声明挤出去**，
# 而 prompt 又强制「必须以此为准」——等于拿别人的仓库当本文的（2026-09-04 第 4 轮审计 CONFIRMED）。
_AVAIL_STRONG_STATEMENT_RE = re.compile(
    r"(?i)\b(?:code|data|software|materials?)\s+(?:and\s+\w+\s+)?availability\b"
    r"|\bavailability\s+of\s+(?:code|data)\b|\bdata\s+availability\s+statement\b")
_AVAIL_REPO_RE = re.compile(
    r"(?i)(?:github|gitlab|zenodo|osf|figshare|huggingface|codeocean)\.(?:com|org|io|co)"
    r"|doi\.org/10\.5281")


def extract_availability_statements(full_text: str, max_items: int = _AVAIL_MAX_ITEMS) -> List[str]:
    """从全文里确定性抽取代码/数据可得性声明的原句片段（不调 LLM，纯正则）。

    **先打分、再截断、最后按原文出现顺序输出**（不是「取最先出现的 N 条」）：
    正式声明 +3（`_AVAIL_STRONG_STATEMENT_RE`）、代码/数据仓库直链 +2（`_AVAIL_REPO_RE`）、
    落在文档后 40% +1。理由见 `_AVAIL_STRONG_STATEMENT_RE` 上方注释：引言/相关工作里的泛泛命中
    （`publicly available benchmarks such as MIMIC-III`）成片出现在最前面，先到先得会把文末
    真正的 Data availability 声明挤出上限，而 prompt 又强制「必须以此为准」。
    ⚠️ 那三行打分不是冗余，删掉就退回上述缺陷。

    片段取命中点前后一个窗口并尽量在句边界截断；同一句多次命中只出一次。
    每条 ≤ `_AVAIL_MAX_LEN + 1` 字符（超长截断后补一个省略号）。
    抽不到返回空列表——**空列表 ≠「原文未报告」**，只表示确定性通道没抓到，汇总步照旧。
    """
    text = full_text or ""
    if not text.strip():
        return []
    spans: List[Tuple[int, int]] = []
    for m in _AVAIL_KEY_RE.finditer(text):
        # URL 分支的 \S* 会把句尾的「.」「)」一起吞掉，随后往后找句边界就跳到了下一句——
        # 两句被并成一条、再与下一命中链式合并（实测 20 句坍成 1 条）。先把尾标点退回去。
        m_end = m.end()
        while m_end > m.start() and text[m_end - 1] in ".,;:)]":
            m_end -= 1
        s = max(0, m.start() - _AVAIL_WINDOW)
        e = min(len(text), m_end + _AVAIL_WINDOW)
        # 尽量退到句边界：往前找最近的句号/换行，往后找最近的句号
        head = text[s:m.start()]
        cut = max(head.rfind(". "), head.rfind("\n\n"), head.rfind("。"))
        if cut >= 0:
            s += cut + 1
        tail = text[m_end:e]
        cut2 = min([i for i in (tail.find(". "), tail.find("。"), tail.find("\n\n")) if i >= 0],
                   default=-1)
        if cut2 >= 0:
            e = m_end + cut2 + 1
        # 与上一片段**真正重叠**才合并（同一句里 “Data availability” + URL 多次命中），
        # 恰好首尾相接的是相邻两句，各出一条；用 <= 会把整段可得性声明坍成一条再被截长。
        if spans and s < spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], e))
            continue
        spans.append((s, e))
    seen = set()
    scored = []
    n = max(1, len(text))
    for order, (s, e) in enumerate(spans):
        frag = re.sub(r"\s+", " ", text[s:e]).strip()
        if len(frag) > _AVAIL_MAX_LEN:
            frag = frag[:_AVAIL_MAX_LEN].rstrip() + "…"
        key = frag.lower()
        if not frag or key in seen:
            continue
        seen.add(key)
        # 打分再截断，而不是按出现顺序截断：正式声明总在文末（紧挨参考文献），
        # 而引言/相关工作里的泛泛命中在最前面，先到先得会把真正的声明挤出上限。
        score = 0
        if _AVAIL_STRONG_STATEMENT_RE.search(frag):
            score += 3
        if _AVAIL_REPO_RE.search(frag):
            score += 2
        if s / n >= 0.6:                      # 文档后 40%
            score += 1
        scored.append((-score, order, frag))
    scored.sort()
    return [f for _sc, _o, f in sorted(scored[:max_items], key=lambda x: x[1])]


# 码集与短语表**复用 llm_client 的权威定义**，不再手抄第三遍：这里已经漂过两次
# （先是漏了整词匹配，补上后又漏了 403）。403 = key 被吊销/组织禁用/区域封锁，与
# 401/402 同为「重试与换棒都无用」的鉴权类终局；漏认它会让 fatal_evt 不置位、
# draft_status 落成 "empty" 而非 "api_error"，于是 read_pdf 不打回退协议、反而
# 让 agent 去「核验」一份空草稿。
from .llm_client import _FATAL_CODE_RE as _CREDIT_CODE_RE  # noqa: E402


def is_credit_error(exc) -> bool:
    """判断异常是否为 API 额度/鉴权类（402 余额不足 / 401 / 403 / quota）——这类重试无用，应回退。"""
    s = str(exc).lower()
    # 状态码必须整词匹配。裸子串会被任何含该数字的诊断信息误触——例如
    # "正文 4021 字符" 里的 402 —— 一旦误判就 fatal_evt.set()、cancel 掉整篇
    # 论文剩余的块，还会让 read_pdf 向 agent 打「LLM 无额度」的假警报。
    if _CREDIT_CODE_RE.search(s):
        return True
    return any(k in s for k in (
        "payment required", "insufficient", "balance", "quota",
        "unauthorized", "invalid api key", "no api key", "permission denied"))


def deep_read_chunks(chunks: List[str], llm, model: Optional[str],
                     research_interests: str = "",
                     max_workers: int = 4,
                     meta_out: Optional[list] = None) -> List[Dict[str, Any]]:
    """每块一次强模型调用，产出结构化块笔记。失败块记 error 并继续（不中断整篇）。

    额度/鉴权类失败额外标 `_api_error`，供上层决定是否回退到 subagent 对抗生成。

    meta_out：可选出参列表，各块成功调用的 CallMeta 追加进来（线程安全的 list.append，
    顺序不保证）；不放进块笔记本身——块笔记会被原样序列化进汇总 prompt。

    `research_interests` 保留在签名里只为兼容既有调用，**本步刻意不使用**——
    见 `_CHUNK_PROMPT` 上方注释：画像进通读 prompt 会让模型把主观关联写成原文事实。

    各块相互独立，用线程池并发（`max_workers=4`，与 llm_client 的 _AGENT_SEMAPHORE
    对齐；回退串行传 1 即可）。结果按块序号回填后依序拼装，输出与串行版逐块一致。
    遇 402/401 类致命错误时取消未开始的块避免空转，但被取消块仍按块号补
    `{"_chunk": i, "_error": True, "_api_error": True}` 占位——下游 ingest_pdf 靠
    notes 长度与 n_ok/n_api 计数判 draft_status="api_error"，占位保证判定不漂移
    （串行版遇 402 会把每一块都试一遍并逐块记 _api_error，语义等价）。
    """
    total = len(chunks)
    fatal_evt = threading.Event()  # 402/401 类致命错误：所有后续调用只会重复烧钱空转

    def _read_one(i: int, chunk: str) -> Dict[str, Any]:
        # 主线程的 cancel() 与线程池取下一个任务之间有竞态（快调用时 cancel 常常
        # 赶不上）；worker 自己查事件短路，保证致命错误后不再发起任何 LLM 调用
        if fatal_evt.is_set():
            return {"_chunk": i, "_error": True, "_api_error": True}
        prompt = _CHUNK_PROMPT.format(idx=i, total=total, chunk=chunk)
        try:
            resp, _m = call_llm_with_meta(llm, prompt, model=model, max_tokens=8192, json_mode=True)
            if meta_out is not None and _m is not None:
                meta_out.append(_m)
        except Exception as e:
            logger.warning("  ⚠️ 通读块 {}/{} 失败: {}".format(i, total, e))
            api = is_credit_error(e)
            if api:
                fatal_evt.set()
            return {"_chunk": i, "_error": True, "_api_error": api}
        data = _loads_lenient(resp)
        if isinstance(data, dict):
            data["_chunk"] = i
            logger.info("  📖 通读块 {}/{} ✓".format(i, total))
            return data
        preview = (resp or "").strip().replace("\n", " ")[:160]
        logger.warning("  ⚠️ 通读块 {}/{} JSON 解析失败（前 160 字: {!r}）".format(i, total, preview))
        return {"_chunk": i, "_error": True}

    results: Dict[int, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_read_one, i, chunk): i
                   for i, chunk in enumerate(chunks, 1)}
        cancelled = False
        for fut in as_completed(futures):
            i = futures[fut]
            try:
                results[i] = fut.result()
            except CancelledError:
                continue  # 被取消的块收尾统一补占位
            if not cancelled and results[i].get("_api_error"):
                cancelled = True  # 未开始的 future 直接取消（事件短路兜底竞态窗口）
                for f in futures:
                    f.cancel()

    notes: List[Dict[str, Any]] = []
    for i in range(1, total + 1):
        # 被取消/未运行的块补占位条目（见 docstring 的致命路径契约）
        notes.append(results.get(i) or {"_chunk": i, "_error": True, "_api_error": True})
    return notes


_SYNTH_OUTPUT_SPEC = """
请汇总为如下分节的精读，句级组织。按**对后续工作流的用途**给句子打 tag：
- "可引用证据"：含具体数字/效应量/可溯源结果，写作可直接取证
- "可反驳观点"：作者的主张/立场/可质疑处，是写 critique 的靶子
- "方法论借鉴"：方法/建模思路有方法学借鉴价值
其余句子 tag 置 null（如纯背景/动机）。

只输出 JSON（不要额外文字）：
{{
  "one_line": "一句话说清这篇对研究者的用处（≤30字）",
  "sections": [
    {{"heading": "研究问题", "sentences": [{{"text": "…", "tag": null}}]}},
    {{"heading": "方法与数据", "sentences": [{{"text": "…", "tag": "方法论借鉴"}}]}},
    {{"heading": "实验方法", "sentences": [{{"text": "…（数据集/划分/超参/评估协议/基线/代码可得性；原文未报告的写「原文未报告：X」）", "tag": "方法论借鉴"}}]}},
    {{"heading": "结果与效应量", "sentences": [{{"text": "…（保留关键数值）", "tag": "可引用证据"}}]}},
    {{"heading": "图表与补充材料要点", "sentences": [{{"text": "…", "tag": null}}]}},
    {{"heading": "局限与可质疑点", "sentences": [{{"text": "…", "tag": "可反驳观点"}}]}},
    {{"heading": "对我研究的联想", "sentences": [{{"text": "…", "tag": "方法论借鉴"}}]}},
    {{"heading": "逐节通读要点", "sentences": [{{"text": "…", "tag": null}}]}}
  ]
}}"""


_SYNTH_PROMPT = """你在把一篇论文的逐块通读笔记汇总成一份结构化的深度精读，供研究者引用。

研究者的研究主线（**仅用于写「对我研究的联想」一节**）：
{research_interests}

⚠️ 画像的使用边界（违反会让札记库长期失真，务必遵守）：
1. 除「对我研究的联想」外，**其余各节只能复述块笔记里确有的内容**，不得引入画像里的术语、
   框架或方法构想。原文没出现的词（如 {contamination_examples}等）就不许出现在
   研究问题/方法与数据/结果与效应量/图表要点/局限各节里。
2. **不要把原文措辞升格**：原文写 "non-random"、"违反 MAR 假设"、"非完全随机缺失"，
   就照原样写，不要替它归类成 {example_framework} 或别的理论框架。
3. **不要把研究者的想法写成论文提出的东西**。「对我研究的联想」里的每一句都要能看出
   是"我由此想到"，而不是"该文提出"。
4. 若这篇论文其实与研究主线关系不大，「对我研究的联想」写一两句实话即可，**不要硬凑关联**。
   但若研究主线里写明了「本批阅读目的」，请按那个目的来写联想——它说明了研究者为什么要读这篇。

代码 / 数据可得性声明（由程序从全文**确定性抽取**的原句片段；非空时「实验方法」节的
代码/数据可得性**必须以此为准**，不得写「原文未报告」；为空时才按块笔记判断）：
{availability}

⚠️ 块笔记里的每条参数/数字都标了所属算例；汇总时**不得把 A 算例的设置挂到 B 算例上**，
归属不明的参数句宁可略去。

逐块笔记（JSON 数组）：
{chunk_notes}
""" + _SYNTH_OUTPUT_SPEC


# 分层汇总的 reduce 层专用模板：输入是各分块组已汇总出的分节精读（partials：
# {"_source_chunks", "one_line", "sections"}），不是逐块笔记。沿用 chunks 模板会要求
# 模型按「算例归属」处理一个已不存在算例结构的输入——数字归属约束失去基座，
# 还会让模型误以为这是逐块笔记。两份模板的输出格式段共享 _SYNTH_OUTPUT_SPEC。
_SYNTH_REDUCE_PROMPT = """你在把一篇论文的**多组分段汇总**合成一份结构化的深度精读，供研究者引用。
输入不是逐块通读笔记，而是各分块组已经汇总出的分节精读（JSON 数组，每项含 one_line 与 sections）。

研究者的研究主线（**仅用于写「对我研究的联想」一节**）：
{research_interests}

⚠️ 合成纪律（违反会让札记库长期失真，务必遵守）：
1. 除「对我研究的联想」外，**其余各节只能复述输入各组确有的内容**，不得引入画像里的术语、
   框架或方法构想。输入没出现的词（如 {contamination_examples}等）就不许出现在
   研究问题/方法与数据/结果与效应量/图表要点/局限各节里。
2. **不要把原文措辞升格**：输入写 "non-random"、"违反 MAR 假设"、"非完全随机缺失"，
   就照原样写，不要替它归类成 {example_framework} 或别的理论框架。
3. **不要把研究者的想法写成论文提出的东西**。「对我研究的联想」里的每一句都要能看出
   是"我由此想到"，而不是"该文提出"。
4. **数字与限定语原样保留**：各组结论里的具体数值、单位、条件限定（可能、单中心、
   尚未外部验证、仅摘要层）不得改写、合并或四舍五入；**不得把 A 组的数字挂到 B 组的
   结论上**，归属不明的参数句宁可略去。
5. **组间冲突不裁决**：两组对同一事实的说法不一致时，把两种说法并列并说明各自来自
   哪个组，不要自行取舍或平均。

代码 / 数据可得性声明（由程序从全文**确定性抽取**的原句片段；非空时「实验方法」节的
代码/数据可得性**必须以此为准**，不得写「原文未报告」）：
{availability}

各分组节精读（JSON 数组）：
{chunk_notes}
""" + _SYNTH_OUTPUT_SPEC


def chunked_prompt_version(label: str) -> str:
    """分块深读的 prompt 指纹：块通读 + 汇总（chunks/reduce 两份模板）一起取 md5。"""
    return prompt_fingerprint(label, _CHUNK_PROMPT, _SYNTH_PROMPT, _SYNTH_REDUCE_PROMPT)


# 汇总步喂进 synth prompt 的块笔记总预算。与 settings.closeread_max_chars 零和耦合：
# 每块配额 = 本预算 / 块数。11 块时 60000 给出 5,432/块，而实测块笔记约 5.8k —— 已经在
# 均摊裁剪（日志「块笔记超汇总预算…均摊裁剪」）。2026-08-28 随 max_chars 137400（12 块）
# 同步抬到 66000，维持每块 5,500 的配额，避免多读的尾部反噬已读章节的保真度。
# 改这个数要连着改 settings.closeread_max_chars，并跑 test_closeread_chunk_coupling.py。
_SYNTH_NOTES_BUDGET = 66000


def _shrink_note(note: Dict[str, Any], budget: int) -> Tuple[Dict[str, Any], bool]:
    """把单块笔记裁进 budget 字符内：轮转丢弃各列表字段的尾部条目，保持 JSON 合法。

    轮转（而不是先削光 method_details 再削 key_numbers）是为了让四类要点等比例受损，
    否则某一类会整类消失。
    """
    out: Dict[str, Any] = {k: (list(v) if isinstance(v, list) else v) for k, v in note.items()}

    def size(d) -> int:
        return len(json.dumps(d, ensure_ascii=False))

    if size(out) <= budget:
        return out, False
    list_keys = [k for k, v in out.items() if isinstance(v, list) and v]
    while list_keys and size(out) > budget:
        progressed = False
        for k in list(list_keys):
            if out[k]:
                out[k].pop()
                progressed = True
                if size(out) <= budget:
                    break
            if not out[k]:
                list_keys.remove(k)
        if not progressed:
            break
    out["_truncated"] = True
    return out, True


def _pack_chunk_notes(usable: List[Dict[str, Any]], budget: int = _SYNTH_NOTES_BUDGET,
                      info: Optional[Dict[str, Any]] = None) -> str:
    """把块笔记序列化进预算内，**保证每一块都有代表**。

    此前是裸 `json.dumps(usable)[:budget]`：切点落在 JSON 串中间（模型拿到的是残缺
    结构），更要命的是尾部整块静默消失——而论文尾部正是结果/局限/附录，恰是
    _SYNTH_PROMPT 里价值最高的三节。实测一份 229 页 / 49 块的**已归档 final** bundle，
    60000 预算摊到每块只有 1224 字符，末尾约 14 块（近 30%）从未进入汇总 prompt；
    该 bundle 的草稿里用「论文目录中提及的附录 D」描述附录内容，正是只看到 TOC 的指纹。
    manual 链路不设块数上限（auto 侧 deep_close_read 有 max_chunks=12 兜着），是独有的洞。
    """
    full = json.dumps(usable, ensure_ascii=False)
    if len(full) <= budget:
        return full
    # 预算要先扣掉 JSON 数组自身的开销：括号 2 + 分隔符 2(n-1) + 每块的 _truncated 标记。
    # 不扣就必然溢出，于是明明还剩几百字符头寸却要去丢整块（实测 40/49/60 块各白丢 1/1/2 块）。
    _MARK = len(', "_truncated": true')
    _overhead = 2 + 2 * max(0, len(usable) - 1) + len(usable) * _MARK
    per = max(200, (budget - _overhead) // max(1, len(usable)))
    packed, n_trunc = [], 0
    for n in usable:
        shrunk, did = _shrink_note(n, per)
        packed.append(shrunk)
        n_trunc += 1 if did else 0
    out = json.dumps(packed, ensure_ascii=False)
    dropped = 0
    # 均摊后仍超（各块不可压缩底座之和过大）才退到丢块，且从**中段**丢：
    # 头部是背景/方法、尾部是结果/局限，两端都比中段贵。
    while len(out) > budget and len(packed) > 1:
        packed.pop(len(packed) // 2)
        dropped += 1
        out = json.dumps(packed, ensure_ascii=False)
    msg = ("块笔记超汇总预算（{} 块 / {} 字符 > {}）：已按每块 {} 字符均摊裁剪 {} 块"
           .format(len(usable), len(full), budget, per, n_trunc)
           + ("、并丢弃中段 {} 块".format(dropped) if dropped else "")
           + "——被裁的是每块笔记的尾部条目"
           + ("；丢块从中段起（两端更贵）" if dropped else ""))
    logger.warning("  ⚠️ {}".format(msg))
    if info is not None:
        info["note"] = msg
        info["n_truncated"] = n_trunc
        info["n_dropped"] = dropped
    return out


def _synth_prompt(packed: str, research_interests: str,
                  availability: Optional[List[str]], *,
                  reduce: bool = False) -> str:
    avail_txt = ("\n".join("- {}".format(a) for a in availability)
                 if availability else "（程序未抓到明确的可得性声明）")
    template = _SYNTH_REDUCE_PROMPT if reduce else _SYNTH_PROMPT
    terms = [t for t in get_contamination_example_terms() if t]
    return template.format(
        research_interests=research_interests or "（未提供）",
        contamination_examples="、".join(terms) or "原文未使用的研究术语",
        example_framework=terms[0] if terms else "原文未使用的理论框架",
        availability=avail_txt,
        chunk_notes=packed)


def _call_synthesis(packed: str, llm, model: Optional[str], research_interests: str,
                    availability: Optional[List[str]], budget_info: Optional[Dict[str, Any]],
                    *, stage: str = "汇总", trace: Optional[List[Dict[str, Any]]] = None,
                    source_chunks: Optional[List[Any]] = None,
                    input_kind: str = "chunks"):
    """执行一层汇总并解析。失败原因带层级，绝不在此处裁剪输入。

    input_kind="partials" 时用 reduce 模板：该层输入是上一层的分组结果，不是逐块笔记。
    """
    if budget_info and budget_info.get("hierarchical") is not None:
        budget_info["hierarchical"]["llm_calls"] += 1
    try:
        resp, meta = call_llm_with_meta(
            llm, _synth_prompt(packed, research_interests, availability,
                                reduce=(input_kind == "partials")),
            model=model, max_tokens=8192, json_mode=True)
    except Exception as e:
        logger.warning("  ⚠️ {} LLM 调用失败: {}".format(stage, e))
        if budget_info is not None:
            budget_info["synth_error"] = "{} LLM 调用失败：{}: {}".format(
                stage, type(e).__name__, str(e)[:200])
        return None, "", None, is_credit_error(e)
    if trace is not None:
        trace.append({"stage": stage, "source_chunks": list(source_chunks or []),
                      **meta_provenance(meta)})
    one_line = ""
    try:
        one_line = (json.loads(_strip_json(resp)).get("one_line") or "").strip()
    except Exception:
        pass
    cr = parse_closeread(resp)
    if cr is None and budget_info is not None:
        budget_info["synth_error"] = (
            "{}返回不可解析为分节精读（响应 {} 字符；块笔记打包 {} 字符 / 预算 {}；"
            "响应开头：{!r}）".format(stage, len(resp or ""), len(packed), _SYNTH_NOTES_BUDGET,
                                   (resp or "")[:120]))
    return cr, one_line, meta, False


def _source_chunk_ids(note: Dict[str, Any]) -> List[Any]:
    ids = note.get("_source_chunks")
    if isinstance(ids, list):
        return ids
    return [note["_chunk"]] if note.get("_chunk") is not None else []


def _partition_synth_notes(notes: List[Dict[str, Any]], budget: int
                           ) -> List[List[Dict[str, Any]]]:
    """按 JSON 实际长度分组，不删条目。单条就超预算时明确失败，而非削它。"""
    groups: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    for note in notes:
        if len(json.dumps([note], ensure_ascii=False)) > budget:
            raise ValueError("单条笔记自身超过汇总预算 {} 字符，无法无损分组".format(budget))
        candidate = current + [note]
        if current and len(json.dumps(candidate, ensure_ascii=False)) > budget:
            groups.append(current)
            current = [note]
        else:
            current = candidate
    if current:
        groups.append(current)
    return groups


def _synthesize_layered(notes: List[Dict[str, Any]], llm, model: Optional[str],
                        research_interests: str, availability: Optional[List[str]],
                        budget_info: Optional[Dict[str, Any]], trace: List[Dict[str, Any]],
                        *, depth: int = 0, input_kind: str = "chunks"):
    """超预算时 map-reduce：每组先看全量原始笔记，再汇总各组结果。

    递归输入既可能是原始块笔记，也可能是上一层的 sections；两者都完整序列化，
    不调用 _pack_chunk_notes。这样「超预算」不再等价于「轮转删尾部条目」。
    input_kind 跟随本层输入：chunks=原始块笔记（用逐块模板），partials=上层分组
    结果（用 reduce 模板——输入已无算例结构，数字归属约束须落在「组」上）。
    """
    packed = json.dumps(notes, ensure_ascii=False)
    if len(packed) <= _SYNTH_NOTES_BUDGET:
        source_ids = [cid for note in notes for cid in _source_chunk_ids(note)]
        return _call_synthesis(packed, llm, model, research_interests, availability,
                               budget_info, trace=trace, source_chunks=source_ids,
                               input_kind=input_kind)
    if depth >= 3:
        if budget_info is not None:
            budget_info["synth_error"] = "分层汇总达到 3 层后仍超预算，已停止，未裁剪输入"
        return None, "", None, False
    try:
        groups = _partition_synth_notes(notes, _SYNTH_NOTES_BUDGET)
    except ValueError as e:
        if budget_info is not None:
            budget_info["synth_error"] = str(e)
        return None, "", None, False
    if len(groups) < 2:
        if budget_info is not None:
            budget_info["synth_error"] = "超预算但无法拆成至少两组，已停止，未裁剪输入"
        return None, "", None, False

    logger.info("  🧩 块笔记 {} 字符超预算：第 {} 层分成 {} 组分层汇总，不裁剪条目".format(
        len(packed), depth + 1, len(groups)))
    if budget_info and budget_info.get("hierarchical") is not None:
        budget_info["hierarchical"]["max_layer"] = max(
            budget_info["hierarchical"]["max_layer"], depth + 1)
        budget_info["hierarchical"]["groups"] += len(groups)
    partials = []
    for i, group in enumerate(groups, 1):
        group_packed = json.dumps(group, ensure_ascii=False)
        cr, one_line, _meta, api_err = _call_synthesis(
            group_packed, llm, model, research_interests, availability, budget_info,
            stage="分层汇总第 {} 层第 {} 组".format(depth + 1, i),
            trace=trace, source_chunks=[cid for note in group for cid in _source_chunk_ids(note)],
            input_kind=input_kind)
        if cr is None:
            return None, "", None, api_err
        source_ids = [cid for note in group for cid in _source_chunk_ids(note)]
        partials.append({
            "_source_chunks": source_ids,
            "one_line": one_line,
            "sections": cr.model_dump(mode="json")["sections"],
        })
    next_packed = json.dumps(partials, ensure_ascii=False)
    if len(next_packed) >= len(packed):
        if budget_info is not None:
            budget_info["synth_error"] = (
                "分层汇总第 {} 层后未缩水（{} → {} 字符），已停止，未裁剪输入".format(
                    depth + 1, len(packed), len(next_packed)))
        return None, "", None, False
    return _synthesize_layered(partials, llm, model, research_interests, availability,
                                budget_info, trace, depth=depth + 1, input_kind="partials")


def synthesize_deep_read(chunk_notes: List[Dict[str, Any]], llm, model: Optional[str],
                         research_interests: str,
                         budget_info: Optional[Dict[str, Any]] = None,
                         availability: Optional[List[str]] = None
                         ) -> Tuple[Optional[CloseReading], str, bool]:
    """把块笔记汇总为扩展分节 CloseReading。返回 (CloseReading|None, one_line, api_error)。

    超过汇总预算时走分层汇总，每组都看未裁剪输入；分层失败就返回 None，让调用方
    走既有的失败/回退协议，不再退回「删块笔记尾部条目后仍报成功」的旧路径。

    budget_info：可选出参。分层时写 hierarchical（源块数/组数/层数/调用数）；失败写
    synth_error（异常类型+消息，或不可解析响应的长度/预算/开头）。旧 note/n_truncated/
    n_dropped 只由独立的 _pack_chunk_notes 保留给存量调用与兼容测试，本函数不再写入。

    availability：extract_availability_statements 抽出的代码/数据可得性原句，非空时进 prompt
    并要求「实验方法」节以它为准（第 3 类系统性错误：漏报成「原文未报告」）。
    """
    usable = [n for n in chunk_notes if not n.get("_error")]
    if not usable:
        return None, "", False
    if budget_info is None:
        budget_info = {}                    # provenance 不能依赖调用方是否提供出参
    full = json.dumps(usable, ensure_ascii=False)
    hierarchical = len(full) > _SYNTH_NOTES_BUDGET
    if hierarchical and budget_info is not None:
        budget_info["hierarchical"] = {
            "source_chunks": len(usable), "groups": 0, "max_layer": 0, "llm_calls": 0,
        }
    trace: List[Dict[str, Any]] = []
    cr, one_line, meta, api_err = _synthesize_layered(
        usable, llm, model, research_interests, availability, budget_info, trace)
    if cr is not None:
        cr.from_full_text = True
        cr.model = model
        cr.source = "manual-pdf"
        apply_meta_to_closereading(cr, meta)       # final reduce 的应答者
        if any(call.get("fell_back") for call in trace):
            cr.fell_back = True                   # 任一组回退都不能被最终组 False 覆盖
        cr.prompt_version = chunked_prompt_version("manual-synth")
        cr.synth_truncated = False
        cr.synth_dropped_chunks = 0
        cr.synthesis_mode = "hierarchical" if hierarchical else "single"
        cr.synthesis_models = list(dict.fromkeys(
            call["served_model"] for call in trace if call.get("served_model"))) or None
        cr.synthesis_provenance = {
            "mode": cr.synthesis_mode,
            "source_chunks": len(usable),
            "groups": (budget_info or {}).get("hierarchical", {}).get("groups", 0),
            "max_layer": (budget_info or {}).get("hierarchical", {}).get("max_layer", 0),
            "llm_calls": len(trace),
            "calls": trace,
        }
        if budget_info and budget_info.get("hierarchical"):
            budget_info["hierarchical"]["status"] = "ok"
            budget_info["hierarchical"]["calls"] = trace
            logger.info("  ✅ 分层汇总完成：{}".format({
                k: v for k, v in budget_info["hierarchical"].items() if k != "calls"}))
    elif budget_info and budget_info.get("hierarchical"):
        budget_info["hierarchical"]["status"] = "failed"
        budget_info["hierarchical"]["calls"] = trace
    return cr, one_line, api_err


# ---------------- 组装 segment + bundle ----------------

def build_segment(meta: PaperMetadata, abstract_en: str, abstract_zh: str,
                  close_reading: Optional[CloseReading], one_line: str) -> PaperSegment:
    """把元数据 + 摘要 + 精读组装为 PaperSegment（手动选入即 INCLUDE、最高优先级）。"""
    fd = FilterDecision(
        paper_id=meta.paper_id, title=meta.title,
        verdict="included", decision="INCLUDE",
        stage="manual_pick", reason="手动选入深度精读",
        one_line=one_line or "手动深度精读文献", confidence=1.0,
    )
    seg = PaperSegment(
        segment_id=1, paper_id=meta.paper_id,
        original_abstract=abstract_en, translated_abstract=abstract_zh,
        metadata=meta, status=DigestStatus.COMPLETED,
        priority_score=1.0, priority_reason="手动深度精读",
        filter_decision=fd,
    )
    if close_reading is not None:
        seg.close_reading = close_reading
    return seg


def bundle_path(notes_dir: Path, month: str, paper_id: str) -> Path:
    return Path(notes_dir) / "manual" / month / "{}{}".format(paper_id[:16], BUNDLE_SUFFIX)


def write_bundle(bundle_file: Path, *, status: str, month: str, pdf_path: str,
                 metadata_source: str, segment: PaperSegment,
                 close_reading_script: Optional[CloseReading],
                 close_reading_final: Optional[dict] = None,
                 cross_check_report: Optional[dict] = None,
                 draft_status: str = "ok", draft_note: str = "",
                 n_pages: Optional[int] = None) -> Path:
    """落盘/更新 bundle JSON。

    draft_status：脚本深读草稿状态（五态，与 ingest_pdf 的判定一一对应；协议见
    docs/skills/read-paper/SKILL.md）——
      - "ok"           有草稿，全部块通读成功；
      - "degraded"     **有草稿**，但部分块通读失败——草稿只基于其余块，失败块覆盖的页段
                       须亲读补齐（draft_note 写明失败块号）；
      - "synth_failed" 块通读有成功、**汇总步失败**，无草稿——draft_note 带失败原因
                       （异常类型/消息 或 返回不可解析+长度），走回退协议；
      - "api_error"    LLM 无额度/鉴权失败（401/402/403），无草稿，走回退协议；
      - "empty"        全部块通读失败，无草稿，走回退协议。
    此前 "degraded" 是 if/elif 链的 else 兜底：块全成功、汇总失败也落成它，与 docstring
    「部分块失败」不符，且原因不落盘（2026-09-03 Hoogland 27/27 块成功却无草稿）。

    n_pages：PDF 总页数，给 agent 定亲读窗口用（见 pdf_page_count 的说明）。
    """
    bundle_file = Path(bundle_file)
    bundle_file.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "status": status,
        "draft_status": draft_status,
        "draft_note": draft_note,
        "month": month,
        "pdf_path": pdf_path,
        "n_pages": n_pages,
        "metadata_source": metadata_source,
        "paper_id": segment.paper_id,
        "segment": segment.model_dump(mode="json"),
        "close_reading_script": (close_reading_script.model_dump(mode="json")
                                 if close_reading_script else None),
        "close_reading_final": close_reading_final,
        "cross_check_report": cross_check_report,
    }
    # 原子写：与 notes.py 的三件套、relink_manual_pdfs 的 bundle 回写同一套语义。
    # bundle 是 agent 亲读核验成果的唯一载体，裸 write_text 先截断再写，批量 ingest
    # 途中被 Ctrl-C/杀掉会留下半截 JSON——而半截 bundle 在 _rebuild_month 里只是一条
    # warning（这正是 broken_bundles 回执要解决的那类静默）。tmp 名带 pid，并发安全，
    # 且 `.paper.json.tmp-<pid>` 不匹配两处 `*.paper.json` glob，不会被误当 bundle 读入。
    from .notes_index import _atomic_write        # 函数内 import：与 notes.py 同款避免成环
    _atomic_write(bundle_file, json.dumps(data, ensure_ascii=False, indent=2))
    return bundle_file


def load_bundle(bundle_file: Path) -> Dict[str, Any]:
    return json.loads(Path(bundle_file).read_text(encoding="utf-8"))


def _is_final_bundle(d: Dict[str, Any]) -> bool:
    """守卫口径：status=final **或**已写了 close_reading_final。

    只看 status 会漏掉「agent 写完终稿却忘了翻 status」的 bundle——它在 cmd_finalize
    会被当场拒掉（所以人能发现），但重跑 ingest 时会被当成可覆盖的 draft，静默抹掉
    已完成的核验成果。跨桶扫描落地后能扫到它的路径变多了，这道加固的收益随之变大。
    """
    return d.get("status") == "final" or bool(d.get("close_reading_final"))


def segment_from_bundle(data: Dict[str, Any]) -> PaperSegment:
    """从 bundle 复原 PaperSegment，并用 close_reading_final（有则）覆盖精读。

    agent 可在 bundle 顶层填 `one_line`（一句话用处，≤30字）覆盖 ingest 时的兜底值——
    脚本 synthesize 失败时该值仍是占位符，agent 亲读后给一句更有检索价值的说明。
    """
    seg = PaperSegment.model_validate(data["segment"])
    final = data.get("close_reading_final")
    script = data.get("close_reading_script")
    if final:
        cr = CloseReading.model_validate(final)
        # 终稿是 agent 亲读后的产物，其 model 常是自由文本署名（如 "opus-gen+sonnet-adversarial"），
        # 不是规范模型名。拆两层记：终稿署名 → final_by（原样保留）；规范模型名与应答者留痕
        # 取脚本草稿——终稿覆盖精读后，脚本草稿的模型信息不能丢。
        report = data.get("cross_check_report") or {}
        by = (cr.final_by or (final.get("model") or "").strip()
              or (report.get("reviewer_label") or "").strip() or None)
        cr.final_by = by
        if script:
            sc = CloseReading.model_validate(script)
            cr.model = sc.model
            cr.provider, cr.served_model, cr.fell_back = sc.provider, sc.served_model, sc.fell_back
            cr.chunk_models, cr.prompt_version = sc.chunk_models, sc.prompt_version
        else:
            # 没有脚本草稿：终稿的自由文本不能冒充规范模型名进分组统计
            cr.model = None
        seg.close_reading = cr
    elif script:
        seg.close_reading = CloseReading.model_validate(script)
    one_line = (data.get("one_line") or "").strip()
    if one_line and seg.filter_decision is not None:
        seg.filter_decision.one_line = one_line
    return seg


def find_duplicate(index_path: Optional[Path], meta: PaperMetadata) -> Optional[Dict[str, Any]]:
    """索引里是否已有同文（按 dedup_key）。不阻断 ingest，只把结果交给上层提示。

    读索引失败**必须出声**：静默 None 与「确实没有重复」不可区分，而这条提示正是
    发现「这篇几个月前已经精读过」的唯一途径——吞掉就等于白读一遍。
    """
    if not index_path or not Path(index_path).exists():
        return None
    try:
        from ._citekey_utils import dedup_key_fields
        key = dedup_key_fields(meta.doi, meta.arxiv_id, meta.title, fallback=meta.paper_id,
                               url=getattr(meta, "url", None))
        data = json.loads(Path(index_path).read_text(encoding="utf-8"))
        for e in data.get("papers", []):
            if e.get("dedup_key") == key and not e.get("duplicate_of"):
                return {"month": e.get("month"), "note_file": e.get("note_file"),
                        "citekey": e.get("citekey")}
    except Exception as e:
        logger.warning("  ⚠️ 查重失败（{}: {}）——本篇是否与索引已有文献重复**未知**，请手动确认"
                       .format(type(e).__name__, e))
    return None


def find_final_bundle(notes_dir: Path, month: str, pdf_path: Path,
                      paper_id: str) -> Optional[Path]:
    """**任何月份桶**里是否已有一个 final bundle 在保护这篇 PDF。没有返回 None。

    两条判据**互为兜底**（任一命中即拦），跨桶同样成立：
      · paper_id 命中——先查当月的 O(1) 路径，再在全桶扫描里逐份比对；
      · **同一个 PDF 路径**命中——paper_id 是「标题+前三作者」的哈希，而元数据每次都要重新解析：
        Crossref 超时、DOI 抽取粘连、LLM 抽出的标题措辞不同，都会让同一个 PDF 算出不同的
        paper_id、落到不同的文件名。此时 paper_id 判据完全失效，靠这条兜住。
      反之 PDF 换了文件（重新下载、读完后移出待读目录）时 pdf_path 判据失效，靠 paper_id 兜住。

    **扫全部月份桶而不只是本月**：`--month` 缺省即当月，同一批 PDF 在月边界之后重跑
    （或对 ~/Downloads/待读/ 整目录再跑一次 ingest）会落到另一个桶，同月扫描完全失效。
    守卫保护的是「这个 PDF 已被亲读核验过」，与它归档到哪个月无关。磁盘上已经因此留下
    3 组同 paper_id 跨桶双 final，其中 2 组还把 citekey 分裂成两个键（choi2019/choi2020、
    umPropagate/anonPropagate）。实测全扫 242 份 bundle 仅 0.037s，相对一次分块通读可忽略。
    """
    root = Path(notes_dir) / "manual"
    by_id = bundle_path(notes_dir, month, paper_id)
    if by_id.exists():
        try:
            if _is_final_bundle(load_bundle(by_id)):
                return by_id
        except Exception:
            pass
    if not root.is_dir():
        return None
    try:
        target = Path(pdf_path).resolve()
    except Exception:
        return None
    for bf in sorted(root.glob("*/*{}".format(BUNDLE_SUFFIX))):
        if bf == by_id:
            continue
        try:
            d = load_bundle(bf)
            if not _is_final_bundle(d):
                continue
            # 判据一：paper_id。跨桶同样成立——守卫保护的是「这篇已被亲读核验」，与它
            # 归档到哪个月、PDF 现在躺在哪个目录都无关。只靠 pdf_path 会漏掉最常见的
            # 跨桶形态：同一篇论文第二次拿到的是**另一个文件**（重新下载、或读完后 PDF
            # 已移出待读目录）。磁盘上那 3 组同 paper_id 跨桶双 final 事故，pdf_path
            # 全不相同——只有这条判据拦得住它们。
            if paper_id and d.get("paper_id") == paper_id:
                return bf
            # 判据二：同一个 PDF 路径。paper_id 是「标题+前三作者」的哈希，元数据每次
            # 重解析都可能变（Crossref 超时、DOI 粘连、LLM 标题措辞不同），此时靠它兜住。
            if not d.get("pdf_path"):
                continue
            if Path(d["pdf_path"]).resolve() == target:
                return bf
        except Exception:
            continue
    return None


def ingest_pdf(pdf_path: Path, notes_dir: Path, month: str, llm, *,
               model: Optional[str] = None, email: str = "",
               research_interests: str = "", title_override: str = "",
               index_path: Optional[Path] = None,
               force: bool = False) -> Dict[str, Any]:
    """端到端 ingest 一篇 PDF，落 draft bundle。返回 {bundle, paper_id, meta_source, dup, chunks, ...}。

    force=False 时**拒绝覆盖已 final 的 bundle**：bundle 路径由 paper_id（标题+作者的哈希）决定，
    同一个 PDF 重跑必然落回同一个文件，而 write_bundle 会把 status 写回 draft 且
    close_reading_final / cross_check_report 归 None——agent 亲读核验的成果就此静默消失。
    拦截点放在元数据解析之后、摘要与分块通读之前，顺带省掉整篇的 LLM 开销。
    """
    pdf_path = Path(pdf_path)
    logger.info("📄 ingest: {}".format(pdf_path.name))
    full_text, raw_chars = extract_pdf_text_with_stats(pdf_path)
    if not full_text.strip():
        raise ValueError("PDF 抽不出文本（可能是扫描件/加密）：{}".format(pdf_path))
    text_truncated = raw_chars > len(full_text)
    if text_truncated:
        # 此前这里静默丢尾（raw_chars 被扔掉）。对论文无感，对书是整段整章消失。
        logger.warning("  ⚠️ 全文超上限被截断：{} / {} 字符（丢弃 {:.0%}）——"
                       "书籍请改用 book_digest 按章读，勿走本链路"
                       .format(len(full_text), raw_chars, 1 - len(full_text) / raw_chars))
    n_pages = pdf_page_count(pdf_path)
    first_pages = full_text[:12000]
    ids = extract_pdf_ids(pdf_path, first_pages)
    meta_diag: Dict[str, Any] = {}
    meta, meta_source = resolve_metadata(
        ids, llm=llm, email=email, first_pages_text=first_pages,
        title_override=title_override, diag=meta_diag)
    meta_degraded: List[str] = list(meta_diag.get("degraded") or [])
    logger.info("  元数据来源: {} | {} | DOI={}".format(meta_source, meta.title[:50], meta.doi))

    bundle = bundle_path(notes_dir, month, meta.paper_id)
    if not force:
        guard = find_final_bundle(notes_dir, month, pdf_path, meta.paper_id)
        if guard is not None:
            old = load_bundle(guard)
            # 点名保护它的是哪个桶：跨桶命中时（本月没读过、上个月读过）不说清楚，
            # agent 会困惑「我这个月没读过这篇啊」。
            logger.warning("  ⛔ 已有 final bundle（在 {} 桶），跳过"
                           "（要重跑加 --force，会丢弃已有核验成果）: {}"
                           .format(guard.parent.name, guard))
            return {
                "bundle": str(guard), "paper_id": old.get("paper_id") or meta.paper_id,
                "title": meta.title,
                "meta_source": old.get("metadata_source") or meta_source,
                "doi": meta.doi, "arxiv_id": meta.arxiv_id,
                "authors_n": len(meta.authors or []), "n_pages": old.get("n_pages") or n_pages,
                "chunks": 0, "chunk_ok": 0, "has_close_reading": True,
                "draft_status": old.get("draft_status") or "ok",
                "draft_note": old.get("draft_note") or "",
                "meta_degraded": [],
                "pdf_path": str(pdf_path.resolve()),
                "duplicate": find_duplicate(index_path, meta), "month": month,
                "skipped": "final",
            }

    abstract_en, abstract_zh = extract_abstract(full_text, llm)
    if not abstract_en:
        # 不拿标题冒充摘要：占位值与标题一字不差、无任何标记，读者无从分辨降级。
        # schema 里 original_abstract 默认空串是安全的，notes.py 渲染层会显式落成 *摘要暂无*。
        logger.warning("  摘要抽取失败，札记将显示摘要暂无")

    chunks = chunk_text(full_text)
    logger.info("  分块通读: {} 块（全文 {} 字符）".format(len(chunks), len(full_text)))
    chunk_metas: List[Any] = []
    chunk_notes = deep_read_chunks(chunks, llm, model, research_interests, meta_out=chunk_metas)
    # 代码/数据可得性走确定性抽取，不指望分块 LLM 在最后一块里注意到（第 3 类系统性错误）
    availability = extract_availability_statements(full_text)
    if availability:
        logger.info("  可得性声明：确定性抽到 {} 条，喂进汇总".format(len(availability)))
    budget_info: Dict[str, Any] = {}
    cr, one_line, synth_api_err = synthesize_deep_read(
        chunk_notes, llm, model, research_interests, budget_info=budget_info,
        availability=availability)
    if cr is not None:
        cr.chunk_models = chunk_models_from_metas(chunk_metas)
        if any(m is not None and m.fell_back for m in chunk_metas):
            cr.fell_back = True
        # 草稿与 auto 链路同一道数值防线：「可引用证据」句的数字回查喂入全文
        verify_citable_numbers(cr, full_text, label=meta.paper_id[:8])

    # 草稿状态（五态，语义见 write_bundle docstring）：
    #   有草稿 → ok / degraded（部分块失败）；无草稿 → api_error / empty / synth_failed。
    # 「有多少块失败」与「汇总有没有成功」是两个独立维度，此前用一条 if/elif 链混判，
    # else 兜底把「块全成功、汇总失败」也落成 degraded，且原因不落盘。
    n_ok = sum(1 for n in chunk_notes if not n.get("_error"))
    n_api = sum(1 for n in chunk_notes if n.get("_api_error"))
    n_total = len(chunk_notes)
    failed_idx = [n.get("_chunk") for n in chunk_notes if n.get("_error")]
    fail_note = ""
    if 0 < n_ok < n_total:
        shown = ", ".join(str(i) for i in failed_idx[:8]) + ("…" if len(failed_idx) > 8 else "")
        fail_note = ("{}/{} 块通读失败（块 {}），草稿只基于其余块——失败块覆盖的页段必须亲读补齐"
                     .format(n_total - n_ok, n_total, shown))
    # 截断也是草稿不完整的一种，且比块笔记裁剪更严重（整段正文根本没进过 LLM）。
    # 五态**都**要带上它：无草稿时 agent 走回退协议亲读，同样得知道尾部有多少没进过通读。
    trunc_note = ("全文被截断：{}/{} 字符，尾部 {:.0%} 未进入通读".format(
        len(full_text), raw_chars, 1 - len(full_text) / raw_chars) if text_truncated else "")
    if cr is not None:
        # 草稿本身可用，但可能是**裁剪过的**块笔记汇总出来的。这条必须落进 bundle：
        # agent 拿草稿当亲读核验基线，只会核验草稿写了的条目，被裁掉的那部分不会被发现。
        draft_status = "degraded" if fail_note else "ok"
        draft_note = " | ".join(p for p in (budget_info.get("note", ""), fail_note, trunc_note) if p)
    elif synth_api_err or (n_api and n_ok == 0):
        draft_status = "api_error"
        draft_note = "LLM 无额度/鉴权失败（如 402），脚本草稿不可用——应回退 subagent 对抗生成"
        if budget_info.get("synth_error"):
            draft_note += " | " + budget_info["synth_error"]
        if trunc_note:
            draft_note += " | " + trunc_note
    elif n_ok == 0:
        draft_status, draft_note = "empty", "全文分块通读均失败，无脚本草稿"
        if trunc_note:
            draft_note += " | " + trunc_note
    else:
        draft_status = "synth_failed"
        draft_note = "块通读 {}/{} 成功，但汇总步失败、无脚本草稿：{}".format(
            n_ok, n_total, budget_info.get("synth_error") or "原因未捕获")
        draft_note = " | ".join(p for p in (draft_note, fail_note, trunc_note) if p)

    seg = build_segment(meta, abstract_en, abstract_zh, cr, one_line)
    dup = find_duplicate(index_path, meta)

    write_bundle(bundle, status="draft", month=month, pdf_path=str(pdf_path.resolve()),
                 metadata_source=meta_source, segment=seg, close_reading_script=cr,
                 draft_status=draft_status, draft_note=draft_note, n_pages=n_pages)
    return {
        "bundle": str(bundle), "paper_id": meta.paper_id, "title": meta.title,
        "meta_source": meta_source, "doi": meta.doi, "arxiv_id": meta.arxiv_id,
        "meta_degraded": meta_degraded,
        "authors_n": len(meta.authors or []), "n_pages": n_pages,
        "chunks": len(chunks), "chunk_ok": n_ok,
        "has_close_reading": cr is not None, "draft_status": draft_status,
        "draft_note": draft_note,
        "pdf_path": str(pdf_path.resolve()), "duplicate": dup, "month": month,
        "skipped": None,
    }
