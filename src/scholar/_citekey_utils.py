# -*- coding: utf-8 -*-
"""
citekey 与索引条目共享工具模块。

将 notes.py 与 notes_index.py 的共同实现（citekey 回退、消歧后缀序列、
优先级分级、entry_from_segment）收敛到单一模块，打破二者之间的循环导入。
"""
import re
from itertools import product
from typing import Dict, List, Any, Optional
from urllib.parse import urlsplit, parse_qs

_STOP_WORDS = {"the", "a", "an", "of", "for", "and", "with", "using", "based",
               "from", "into", "via", "toward", "towards", "study", "novel"}

_TIER_MAP = {"🔴 高": "high", "🔴": "high", "🟠 中": "mid", "🟢 低": "low"}


# ---------------- citekey 生成与消歧 ----------------

def _suffix_seq(max_len: int = 3):
    """消歧后缀序列：b…z、bb…zz、bbb…（仿 BBT）。

    恒为纯小写字母——曾用 chr(ord('b')+n) 递增，'z' 之后落到 '{' '|'，
    而 pandoc 会在这些字符处截断 citekey，把引用**静默指到基键那篇论文**。
    """
    letters = [chr(c) for c in range(ord("b"), ord("z") + 1)]
    for n in range(1, max_len + 1):
        for combo in product(letters, repeat=n):
            yield "".join(combo)


def _fallback_citekey(meta) -> str:
    """headless 回填无 Zotero key 时，生成人读的临时引用键（作者姓+年+标题实词，仿 BBT 动态键）。"""
    author = ""
    if meta.authors:
        first = (meta.authors[0] or "").strip()
        # 邮件解析残缺产物可能形如 ",John"（姓缺失）：split(",")[0] 是空串，
        # 再 split()[-1] 会 IndexError 崩掉整次 write_notes——空姓按无作者处理
        parts = first.split(",")[0].split()
        surname = parts[-1] if parts else ""
        author = "".join(c for c in surname if c.isalpha()).lower()
    year = ""
    if getattr(meta, "publication_date", None):
        year = str(meta.publication_date.year)
    elif getattr(meta, "email_received_at", None):
        year = str(meta.email_received_at.year)
    word = ""
    for w in (meta.title or "").split():
        cw = "".join(c for c in w if c.isalnum())
        if len(cw) >= 4 and cw.lower() not in _STOP_WORDS:
            word = cw[:1].upper() + cw[1:].lower()
            break
    key = "{}{}{}".format(author or "anon", year, word)
    return key or "ref{}".format((meta.doi or meta.paper_id or "x")[:8])


def _priority_tier(rank: int, total: int) -> str:
    """按排名分三级着色标记（Word 里 emoji 可见，跨格式稳定）。"""
    if total <= 1:
        return "🔴"
    if rank < max(1, total // 3):
        return "🔴 高"
    if rank < max(2, 2 * total // 3):
        return "🟠 中"
    return "🟢 低"


# ---------------- 去重键（权威实现，backfill delegate 到此） ----------------

def _norm_title(t: Optional[str]) -> str:
    return "".join(ch.lower() for ch in (t or "") if ch.isalnum())


# 场地原生标识：出版方分配、不可变、全局唯一，但没有 DOI 的会议/评审平台。
# 从 url 里抽，因为这些 id 恰恰就长在 url 上（也长在 PDF 文件名与官方 BibTeX key 上）。
# PMLR：https://proceedings.mlr.press/v287/elsharief25a.html → pmlr:v287/elsharief25a
# OpenReview：https://openreview.net/forum?id=x4UK4GadLd     → openreview:x4UK4GadLd
#
# 用 urlsplit 拆 host/path/query 后再匹配，而不是对整串跑一个正则：正则版要求 slug 紧跟
# `/`、`.html`、`.pdf` 或串尾，且 `?id=` 必须紧跟在 forum/pdf 之后，于是「带 query 无扩展名」
# 「参数换序」「attachment / references 链接」这些真实变体全部抽不出 —— 而抽不出就静默退回
# title: 键，正好回到这一层要解决的问题（标题被解析截断，身份跟着漂）。
# 但放宽的只是「参数位置/顺序」，**不是 path 本身**：OpenReview 仍按白名单只认论文端点
# （_OPENREVIEW_PAPER_PATHS），否则 group/search 页的 `?id=` 会被当成论文身份。
#
# 大小写：PMLR slug 本身全小写，归一化无害；OpenReview 的 forum id 是**区分大小写**的
# base62 串，.lower() 会把两个不同 id 折叠成同一个键 → 并查集判成同一篇 → 落败方被标
# duplicate_of 后被下游一律过滤 —— 即注释里反复强调「代价远高于漏合并」的静默吞篇。
# 故 PMLR 小写归一、OpenReview 原样保留。

# PMLR slug 形态：<姓（可含连字符/数字）> + 两位年 + 消歧后缀（a / b / aa …）。
# 用它在路径段里认 slug，从而绕开镜像路径的分支名/资产目录（main、assets…）与
# 附件后缀（elsharief25a-supp.pdf）。要求至少含一个字母，排除纯数字的分支名（如 2024）。
_PMLR_SLUG_RE = re.compile(r"^(?=.*[A-Za-z])[A-Za-z0-9\-]*?\d{2}[A-Za-z]+$")
_PMLR_VOLUME_RE = re.compile(r"^v\d+$", re.I)
_OPENREVIEW_ID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")

# OpenReview 里 `?id=` 承载**论文身份**的 path 只有这几个；group / search / profile /
# venue 之类的 `?id=` 装的是会场名、检索词、用户名，抽出来当身份键会把两篇不相干的论文
# 判成同一篇（`group?id=NeurIPS` → openreview:NeurIPS）→ 落败方标 duplicate_of 被下游
# 一律过滤，即本模块反复强调「代价远高于漏合并」的静默吞篇。
# PMLR 那一支靠 `^v\d+$` + slug 形态天然只认论文本体，OpenReview 这一支只能靠白名单补齐。
_OPENREVIEW_PAPER_PATHS = {"forum", "pdf", "attachment", "references", "revisions"}


def _pmlr_native_id(host: str, parts: List[str]) -> Optional[str]:
    if host == "proceedings.mlr.press":
        segs = parts
    elif host == "raw.githubusercontent.com" and parts[:1] == ["mlresearch"]:
        segs = parts[1:]          # 官方 GitHub 镜像：/mlresearch/v281/main/assets/<slug>/<slug>.pdf
    else:
        return None
    for i, seg in enumerate(segs):
        if not _PMLR_VOLUME_RE.match(seg):
            continue
        for nxt in segs[i + 1:]:
            stem = nxt.rsplit(".", 1)[0] if "." in nxt else nxt
            if _PMLR_SLUG_RE.match(stem):
                return "pmlr:{}/{}".format(seg.lower(), stem.lower())
        return None
    return None


def _openreview_native_id(host: str, parts: List[str], query: str) -> Optional[str]:
    if host != "openreview.net":
        return None
    # path 白名单：`?id=` 只有长在论文端点上才是论文身份（见 _OPENREVIEW_PAPER_PATHS）。
    # 空 path（openreview.net/?id=x）也不认——首页的 query 不承载身份。
    if not parts:
        return None
    if parts[-1].rsplit(".", 1)[0] not in _OPENREVIEW_PAPER_PATHS:
        return None
    for v in parse_qs(query).get("id", []):
        # 只认 forum/pdf 那种 base62 id；profile 链接的 `~John_Doe1` 带 ~，天然被排除
        if _OPENREVIEW_ID_RE.match(v or ""):
            return "openreview:" + v          # 大小写敏感，原样保留
    return None


def venue_native_id(url: Optional[str]) -> Optional[str]:
    """从 url 抽场地原生标识，形如 `pmlr:v287/elsharief25a`；抽不出返回 None。"""
    u = (url or "").strip()
    if not u:
        return None
    if "://" not in u and not u.startswith("//"):
        u = "//" + u              # 无 scheme 时让 urlsplit 认出 netloc
    try:
        sp = urlsplit(u)
    except Exception:
        return None
    host = (sp.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = [p for p in sp.path.split("/") if p]
    return _pmlr_native_id(host, parts) or _openreview_native_id(host, parts, sp.query)


def _norm_isbn(isbn: Optional[str]) -> str:
    """ISBN 归一：去连字符/空格，统一小写（ISBN-10 校验位 X 归一为 x）。"""
    return "".join(ch for ch in (isbn or "").lower() if ch.isalnum())


def dedup_key_fields(doi: Optional[str], arxiv_id: Optional[str], title: Optional[str],
                     fallback: str = "", url: Optional[str] = None,
                     isbn: Optional[str] = None,
                     chapter_number: Optional[int] = None) -> str:
    """全局去重键：DOI > arXiv id > ISBN（书/章） > 场地原生 id > 规范标题 > fallback。

    ISBN 档（2026-08-25 书籍一等公民）：仅当条目携带 isbn 字段才触发——存量 2396 条
    文章条目均无此字段，重算逐字节不变（W0 审计门验证）。编著文集的章以
    `isbn:<isbn>:ch<NN>` 为键：ISBN+章号由出版方分配、不可变，且比章标题抗解析漂移
    （与 pmlr: 档同一论证）。专著整本一个 `isbn:<isbn>`。

    场地原生 id（PMLR slug / OpenReview id）排在标题之前的理由：它由**出版方分配**、
    不可变、全局唯一，而标题键是派生量——标题被解析截断（本库实测出现过
    "Healthcare Analytics"、"ICU ADMISSION PREDICTION" 这种残条）键就跟着变，
    同一篇论文从不同来源进来会拿到两个键。

    2026-08-15 实测：本库 44 篇无 DOI 的 PMLR 论文里，OpenAlex 只能认出 33 篇，
    且全部经由 arXiv/PubMed（0 篇有 PMLR 落点）；剩下 8 篇在外部库中完全不存在，
    PMLR slug 是它们**唯一**的正经标识符。故这一层不是可选优化，是那批论文的兜底底线。

    排在 arXiv id 之后而非之前：同一篇的预印本记录没有 PMLR url，正刊记录没有 arXiv id，
    两者本就拿不到同一个键——那属于人工裁决层（dedup_overrides.json）的职责，
    不是这里能解决的。

    标题也为空时退回 fallback（paper_id/citekey），避免多篇「三无」论文
    共享空键 "title:" 而被误判为同一篇（丢篇/吞篇）。
    """
    if doi:
        d = doi.strip().lower()
        for prefix in (
            "https://doi.org/",
            "http://doi.org/",
            "https://dx.doi.org/",
            "http://dx.doi.org/",
            "doi:",
        ):
            if d.startswith(prefix):
                d = d[len(prefix):]
                break
        d = d.strip().rstrip(".,;)")
        if d:
            return "doi:" + d
    if arxiv_id:
        ax = arxiv_id.strip().lower()
        if ax.startswith("arxiv:"):
            ax = ax[6:]
        if ax:
            return "arxiv:" + ax
    nisbn = _norm_isbn(isbn)
    if nisbn:
        if chapter_number is not None:
            return "isbn:{}:ch{:02d}".format(nisbn, int(chapter_number))
        return "isbn:" + nisbn
    vid = venue_native_id(url)
    if vid:
        return vid
    t = _norm_title(title)
    if t:
        return "title:" + t
    return "id:" + (str(fallback or "").strip() or "unknown")


def recompute_entry_key(entry: Dict[str, Any]) -> str:
    """按**当前**键梯重算一条索引/sidecar 记录的 dedup_key（落盘的冻结值只当兜底）。

    唯一的重算入口：notes_index.build_month_entries（索引侧）与 ingest._existing_note_dedup_keys
    （整篇覆盖守卫侧）共用。两处曾各写各的——索引侧按新规则重算、守卫侧直读 sidecar 里
    落盘时冻下来的旧键，于是键梯一升级（2026-08-15 加 pmlr:/openreview: 层），同一篇论文
    经两条路拿到两个键：守卫把「本批已覆盖」的论文算成「本批未覆盖」，同 label 重跑被误判
    成「会丢数据」而拒写，提示换 --label —— 而换 label 会真的产出重复札记。

    例外：重算落到 "id:"（doi/arxiv/场地 id/标题全空）且原本存有键时保留原值——sidecar 的
    id: 用 paper_id 兜底，比这里能拿到的 citekey 更稳，重算反而更差。
    """
    rekey = dedup_key_fields(entry.get("doi"), entry.get("arxiv_id"), entry.get("title"),
                             fallback=entry.get("citekey") or "", url=entry.get("url"),
                             isbn=entry.get("isbn"),
                             chapter_number=entry.get("chapter_number"))
    if rekey.startswith("id:") and entry.get("dedup_key"):
        return entry["dedup_key"]
    return rekey


# ---------------- 出版日期精度（CSL issued / Zotero date 的产出层截断） ----------------
#
# 术语消歧：CSL 的 `issued` = **出版日期**，`issue` = **期号**，两者无关，别读混。
#
# 背景：`PaperMetadata.publication_date` 是 date 类型，必须凑齐年月日，于是各来源在只知道
# 年（或年月）时一律补 1。参考文献因此渲染出论文并不存在的月份（"2026 (January)"）。
# 修法是另存 `date_precision` 记录真相，**只在产出层按精度截断**，绝不动 date 本身
# ——publication_date 一旦可空，`_fallback_citekey` 取年与索引 year 字段会跟着塌。

def infer_date_precision(d) -> str:
    """存量条目（date_precision 为 None）的精度启发式。

    只能从"月日长什么样"倒推，必然有误伤：真实 1 月 1 日出版的会被判成 year、
    真实某月 1 日出版的会被判成 month（实测全库分别约 2-3 条与 29 条）。
    代价只是渲染少一级月/日，**年份永不丢**，检索与身份键完全不受影响。
    """
    if d is None:
        return "year"
    if (d.month, d.day) == (1, 1):
        return "year"
    if d.day == 1:
        return "month"
    return "day"


def date_parts(d, precision=None):
    """按精度产出 CSL issued 的 date-parts：day→[[y,m,d]]、month→[[y,m]]、year→[[y]]。"""
    if d is None:
        return None
    p = precision or infer_date_precision(d)
    if p == "year":
        return [[d.year]]
    if p == "month":
        return [[d.year, d.month]]
    return [[d.year, d.month, d.day]]


def date_string(d, precision=None) -> str:
    """按精度产出 ISO 串（Zotero 的 date 字段接受部分日期）：2026 / 2026-05 / 2026-05-05。"""
    if d is None:
        return ""
    p = precision or infer_date_precision(d)
    if p == "year":
        return "{:04d}".format(d.year)
    if p == "month":
        return "{:04d}-{:02d}".format(d.year, d.month)
    return d.isoformat()


# ---------------- 句级标记行语法（三处共有者的唯一真相源） ----------------
#
# 渲染者 notes._paper_section 与 backfill_deepread._render_closeread、解析者
# notes_index.parse_note_md 曾各抄一份正则/格式串。任一处漏改，下一次 regen 会**静默**
# 剥掉页码锚（md 是索引与向量库的上游，剥掉即全链路丢失）。故语法收敛到此处：
#   - 〔可引用证据〕句子文本〔p.247〕
# 页码锚为可选尾组：不带它的历史行照旧匹配，group(3) 为 None。
TAG_MARK = ("可引用证据", "可反驳观点", "方法论借鉴",
            "方法学创新", "重要发现", "研究背景")

TAG_LINE_RE = re.compile(
    r"^- 〔(" + "|".join(TAG_MARK) + r")〕(.*?)(?:\s*〔p\.([0-9][0-9\-–,\s]*)〕)?\s*$")


def render_tag_line(tag: Optional[str], text: str, page: Optional[str] = None) -> str:
    """渲染一条句级标记行（与 TAG_LINE_RE 严格互逆）。"""
    marker = "〔{}〕".format(tag) if tag in TAG_MARK else ""
    anchor = "〔p.{}〕".format(str(page).strip()) if page else ""
    return "- {}{}{}".format(marker, text, anchor)


# ---------------- 句级角色 → highlights（工作流可调取的核心结构） ----------------

def _collect_highlights(triples):
    """把 (section_heading, tag, text[, pages]) 元组流聚合成 highlights[] + tag_counts。

    - tag 经 schema.TAG_TO_ROLE 归一到英文 role slug（citable/refutable/method）；
      映射为 None 的（如旧「研究背景」）丢弃，天然去噪。
    - highlights 项：{role, tag(原始中文), section, text}，供工作流按 role 跨库 jq 检索；
      书籍链路额外带 pages（原书页码锚，如 "247" / "241-259"），文章条目不写此键
      ——保持存量 highlights 逐字节不变。
    - tag_counts 键为 role slug，口径与 highlights 一致（历史/新数据可比）。

    元组长度 3 与 4 均接受：三处调用点（entry_from_segment / notes_index.parse_note_md /
    backfill_deepread.update_sidecar）里只有书籍链路会给第 4 元素。
    """
    from .schema import TAG_TO_ROLE
    highlights: List[Dict[str, Any]] = []
    tag_counts: Dict[str, int] = {}
    for item in triples:
        heading, tag, text = item[0], item[1], item[2]
        pages = item[3] if len(item) > 3 else None
        if not tag:
            continue
        role = TAG_TO_ROLE.get(tag)
        if role is None:
            continue
        hl: Dict[str, Any] = {"role": role, "tag": tag,
                              "section": heading or "", "text": (text or "").strip()}
        if pages:
            hl["pages"] = str(pages).strip()
        highlights.append(hl)
        tag_counts[role] = tag_counts.get(role, 0) + 1
    return highlights, tag_counts


# ---------------- 阅读深度 ----------------

def _reading_depth(cr, series: str) -> Optional[str]:
    """条目的阅读深度。manual 链路必须兜住：pdf_ingest.synthesize_deep_read 不写 reading_depth，
    而 manual 正是全库读得最深的一批（逐块深读）；不兜的话量尺上最深的条目反倒落成 null。
    """
    if cr is None:
        return None
    if series == "manual" or cr.source == "manual-pdf":
        return getattr(cr, "reading_depth", None) or "chunked"
    return getattr(cr, "reading_depth", None)


# ---------------- CSL-JSON 构造（notes 与 notes_index 的唯一实现） ----------------
#
# 两侧曾各抄一份（notes.build_csl_item / notes_index._fallback_csl），姓名拆分与
# type 判定逐字重复——书籍分支要改两处，漏一处就出「同一本书在 references.json 里是
# book、在 all_references.json 里是 article-journal」的产出层分裂。故收敛到此处。

def csl_names(names) -> List[Dict[str, str]]:
    """人名串列表 → CSL name 对象列表。支持 "Last, First" 与 "First Last" 两种写法。"""
    out: List[Dict[str, str]] = []
    for n in (names or []):
        n = (n or "").strip()
        if not n:
            continue
        if "," in n:
            last, _, first = n.partition(",")
            out.append({"family": last.strip(), "given": first.strip()})
        else:
            parts = n.split()
            if len(parts) == 1:
                out.append({"family": parts[0]})
            else:
                out.append({"family": parts[-1], "given": " ".join(parts[:-1])})
    return out


def _preprint_venue(doi: Optional[str], url: Optional[str]) -> Optional[str]:
    """识别常见预印本 DOI 前缀 → 预印本平台名（"" 表示确为预印本但无法细分平台，None 表示非预印本）。"""
    d = (doi or "").strip()
    dl = d.lower()
    ul = (url or "").lower()
    if dl.startswith("10.21203/"):
        return "Research Square"
    if dl.startswith("10.31219/"):
        return "OSF Preprints"
    if dl.startswith("10.1101/"):
        if "medrxiv" in ul or re.match(r"^10\.1101/20\d\d\.\d\d\.\d\d\.\d{8}(?:v\d+)?$", dl):
            return "medRxiv"
        if "biorxiv" in ul or re.match(r"^10\.1101/20\d\d\.\d\d\.\d\d\.\d{6}(?:v\d+)?$", dl):
            return "bioRxiv"
        return ""
    return None


def build_csl_common(*, citekey: str, title: Optional[str], authors=None,
                     entry_type: Optional[str] = None, journal: Optional[str] = None,
                     doi: Optional[str] = None, url: Optional[str] = None,
                     arxiv_id: Optional[str] = None, volume: Optional[str] = None,
                     issue: Optional[str] = None, pages: Optional[str] = None,
                     isbn: Optional[str] = None, publisher: Optional[str] = None,
                     edition: Optional[str] = None, editors=None,
                     container_title: Optional[str] = None, page_range: Optional[str] = None,
                     issued=None) -> Dict[str, Any]:
    """构造 CSL-JSON 条目。entry_type 为 None 时行为与改造前逐字节一致（文章路径）。

    book    → 专著：publisher/edition/ISBN；引用时靠 pandoc 定位符 [@key, p. 247]
    chapter → 编著文集的一章：章标题与章作者在 title/author，书名在 container-title，
              书的编者在 editor，章页码范围在 page
    """
    container = container_title if entry_type == "chapter" else journal
    if entry_type == "book":
        csl_type = "book"
    elif entry_type == "chapter":
        csl_type = "chapter"
    else:
        csl_type = "article-journal" if not arxiv_id or doi else "article"
        pp_venue = _preprint_venue(doi, url)
        if pp_venue is not None and not journal:
            csl_type = "article"
            if pp_venue:
                container = pp_venue

    item: Dict[str, Any] = {"id": citekey, "type": csl_type, "title": title or ""}
    names = csl_names(authors)
    if names:
        item["author"] = names
    if container:
        item["container-title"] = container
    ed_names = csl_names(editors)
    if ed_names:
        item["editor"] = ed_names
    if publisher:
        item["publisher"] = publisher
    if edition:
        item["edition"] = edition
    if isbn:
        item["ISBN"] = isbn
    if doi:
        item["DOI"] = doi
    if url:
        item["URL"] = url
    if volume:
        item["volume"] = volume
    if issue:
        item["issue"] = issue
    page = page_range if entry_type == "chapter" else pages
    if page:
        item["page"] = page
    if issued:
        item["issued"] = issued
    return item


# ---------------- 书籍/章节条目字段（一等公民，2026-08-25） ----------------
#
# 全部可选：条目**不带**这些键时行为与改造前完全一致（文章路径零影响）。
# entry_type 缺席 = 文章（不是显式写 "article"），这样存量索引不需要迁移。
#   book    专著整本一条（Little & Rubin：一个 citekey，引用时用页码定位符）
#   chapter 编著文集的一章（JAMA Users' Guides：章作者各异，章才是可引单元）
BOOK_ENTRY_FIELDS = ("entry_type", "isbn", "publisher", "edition", "editors",
                     "book_key", "container_title", "chapter_number", "page_range")


# ---------------- 来源字段（可信度加固 WO-2）----------------
#
# 裁决来源 + 精读来源，平铺进索引条目（与 fulltext_* 同风格）。口径：
#   · 缺失 / None = 未知（老 sidecar、老 digest），与 fulltext_truncated 同一套「缺失≠false」；
#   · 不进 md 正文（来源不是裁决，不需要人读；写进 md 会踩 md+sidecar+表格三处同步的雷）；
#   · 老 segment（无应答者留痕）产出的这些键全为 None，provenance_origin 也不会冒充 native。
PROVENANCE_FIELDS = (
    "decision_source", "decision_provider", "decision_model", "decision_model_verified",
    "decision_prompt_version", "decision_at",
    "closeread_provider", "closeread_model", "closeread_model_verified",
    "closeread_prompt_version", "closeread_at", "closeread_final_by",
    "provenance_origin",
)


def _date_iso(dt) -> Optional[str]:
    """datetime/date → ISO 日期串；取不到 None。"""
    if dt is None:
        return None
    try:
        return dt.date().isoformat() if hasattr(dt, "date") else dt.isoformat()
    except Exception:
        return None


def _decision_source(fd, series: str) -> Optional[str]:
    """裁决由谁做出：digest（filter-v3 LLM 流水线）/ manual / manual_pick / keyword_fallback。

    manual 系列的老 segment 的 stage 仍是名不副实的 llm_judge，按 series 纠正为 manual；
    其余旧来源（promotion-scan-... / unknown-legacy）由 WO-3 的 overlay 回填，这里不推测。
    """
    if fd is None:
        return None
    if fd.stage == "manual_pick":
        return "manual" if series == "manual" else "manual_pick"
    if series == "manual":
        return "manual"
    if fd.stage in ("keyword_fallback", "whitelist_keyword", "blacklist_keyword"):
        return "keyword_fallback"
    if fd.stage == "llm_judge":
        return "digest"
    return None


def provenance_fields(fd, cr, series: str = "auto") -> Dict[str, Any]:
    """FilterDecision + CloseReading → 索引来源键（见 PROVENANCE_FIELDS）。

    *_model = 应答方自报的 served_model，取不到退回请求值 model；*_model_verified
    标记取的是不是自报值（False = 只是请求值，回退链换人后可能不准）。
    """
    d_served = getattr(fd, "served_model", None) if fd else None
    d_model = (d_served or getattr(fd, "model", None)) if fd else None
    c_served = getattr(cr, "served_model", None) if cr else None
    c_model = (c_served or getattr(cr, "model", None)) if cr else None
    native = bool((fd and (getattr(fd, "provider", None) or d_served))
                  or (cr and (getattr(cr, "provider", None) or c_served)))
    return {
        "decision_source": _decision_source(fd, series),
        "decision_provider": getattr(fd, "provider", None) if fd else None,
        "decision_model": d_model,
        "decision_model_verified": (bool(d_served) if d_model else None),
        "decision_prompt_version": getattr(fd, "prompt_version", None) if fd else None,
        "decision_at": _date_iso(getattr(fd, "decided_at", None)) if fd else None,
        "closeread_provider": getattr(cr, "provider", None) if cr else None,
        "closeread_model": c_model,
        "closeread_model_verified": (bool(c_served) if c_model else None),
        "closeread_prompt_version": getattr(cr, "prompt_version", None) if cr else None,
        "closeread_at": _date_iso(getattr(cr, "read_at", None)) if cr else None,
        "closeread_final_by": getattr(cr, "final_by", None) if cr else None,
        "provenance_origin": "native" if native else None,
    }


# ---------------- 从内存对象构造条目（write_notes sidecar 复用，无损） ----------------

def entry_from_segment(seg, citekey: str, rank: int, total: int,
                       citekey_source: str = "fallback",
                       series: str = "auto") -> Dict[str, Any]:
    """从 PaperSegment 直接构造索引条目（不含 month/note_file 等落盘上下文，索引时补）。"""
    meta = seg.metadata
    fd = seg.filter_decision
    cr = seg.close_reading

    year = None
    if getattr(meta, "publication_date", None):
        year = meta.publication_date.year
    elif getattr(meta, "email_received_at", None):
        year = meta.email_received_at.year

    highlights, tag_counts = _collect_highlights(
        (sec.heading, st.tag, st.text, getattr(st, "page", None))
        for sec in (cr.sections if cr else [])
        for st in sec.sentences)

    entry = {
        "citekey": citekey,
        "citekey_source": citekey_source,
        "series": series,
        "doi": meta.doi or None,
        "arxiv_id": meta.arxiv_id or None,
        "title": meta.title or "",
        "title_zh": (seg.metadata.translated_title or seg.translated_title) or None,  # LLM 写的是 metadata 侧；seg 侧从未被赋值，此前 title_zh 恒 None、中文标题检索信号从未生效
        "authors": list(meta.authors or []),
        "year": year,
        "journal": meta.journal or None,
        "url": meta.url or None,
        "priority_tier": _TIER_MAP.get(_priority_tier(rank, total), "low"),
        "priority_rank": rank + 1,
        "priority_score": round(float(seg.priority_score or 0.0), 4),
        "decision": fd.decision if fd else None,
        "one_line": (fd.one_line or "") if fd else "",
        "bucket": list(fd.bucket) if fd and fd.bucket else [],
        "role": (fd.role if fd and fd.role and fd.role != "NONE" else None),
        "confidence": (fd.confidence if fd else None),
        "flags": list(fd.flags) if fd and fd.flags else [],
        "has_full_text_reading": bool(cr and cr.from_full_text),
        "reading_source": (cr.source if cr else None),
        "fulltext_chars": (cr.body_chars if cr else None),
        "fulltext_chars_raw": (cr.body_chars_raw if cr else None),
        "fulltext_truncated": (cr.truncated if cr else None),
        # 截断成因拆开记（2026-09-05）：两种成因后果相反（总上限截尾 → 抬/加第二轮有用；
        # 单页削页 → 抬总上限无用）。缺失 = 未知（老 sidecar），同 fulltext_truncated 的口径。
        "fulltext_truncated_by_total_cap": (getattr(cr, "truncated_by_total_cap", None) if cr else None),
        "fulltext_truncated_by_page_cap": (getattr(cr, "truncated_by_page_cap", None) if cr else None),
        "fulltext_tail_chars": (getattr(cr, "tail_chars", None) if cr else None),
        "reading_depth": _reading_depth(cr, series),
        **provenance_fields(fd, cr, series),
        "tag_counts": tag_counts,
        "highlights": highlights,
        "dedup_key": dedup_key_fields(meta.doi, meta.arxiv_id, meta.title,
                                      fallback=meta.paper_id,
                                      url=getattr(meta, "url", None),
                                      isbn=getattr(meta, "isbn", None),
                                      chapter_number=getattr(meta, "chapter_number", None)),
    }
    # 书籍字段只在存在时写入：文章条目的 dict 形状（及其 json 落盘）保持逐字节不变。
    for field in BOOK_ENTRY_FIELDS:
        val = getattr(meta, field, None)
        if val:
            entry[field] = list(val) if isinstance(val, (list, tuple)) else val
    return entry
