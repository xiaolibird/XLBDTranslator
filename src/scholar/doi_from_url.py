# -*- coding: utf-8 -*-
"""从出版商 URL 里直接取 DOI（零联网，纯函数）。

为什么：周批补全走 Crossref 标题模糊检索，受公共池限速（1 req/s、并发 1）且本质是
模糊匹配——2026-11-30 实测：一篇 ICM Experimental 论文被按标题的检索配成 figshare
数据集的 DOI，Unpaywall 随之 404、全文落空，错的 DOI 还进了身份键。而提醒邮件里的
出版商 URL 本身就带着 DOI（springer `/article/10.1186/…`、sagepub `/doi/full/10.1177/…`、
ovid `…/abstract/10.1097/…~slug`），当天批次 41 条里 18 条可直取、免联网。

只认**形态已知的站点**（_KNOWN_HOSTS / _HOST_SUFFIXES，取自全库 996 条 URL 含 DOI
条目的 68 个真实站点，2026-11-30 盘点）：未收录的站点返回 None、照旧走联网检索——
宁可少取，不能取半截或取错。规则对全库逐条回验过（URL 取出的 DOI 与联网补全得到
的 DOI 比对，除当时已知的 1 条错配外全部一致）；新出版商形态出现时往名单里加一行
即可，未收录不丢数据（联网路径兜底）。
"""
import re
from typing import Optional
from urllib.parse import urlsplit, unquote

# DOI 起始（registrant）与合法字符段：空白/引号/尖括号是 URL 结构，#/?/&/= 是片段、
# 查询或键值分隔符（PLOS/ASM 的 `?id=10.1371/…` 里 DOI 从 `=` 之后开始，捕获中段
# 不再吃 `=`）。DOI 本身可含 / 与 . 等，捕获吃满到第一个分隔符为止，尾部杂志 slug
# 再按规则裁。
_DOI_RUN = re.compile(r"10\.\d{4,9}/[^\s\"'<>&#?=]+", re.I)

# 这些站的 DOI 总段数固定，URL 会把站内文章 id、甚至「id + 文章号重复」追加在后面
# （OUP：/doi/10.1093/jamia/ocaa343/6140019/ocaa343；Karger：…/10.1159/bpu/abpag007/954375/<标题
# slug>；MIT Press：…/10.1162/tacl.a.612/135721；mednexus：…/10.1016/j.cpt.2026.09.005 后跟
# 渲染尾巴）。registrant 后跟几段按全库实测：OUP/Karger 三段，MIT/mednexus 两段。
_HOST_DOI_SEGMENTS = {"academic.oup.com": 3, "karger.com": 3,
                      "direct.mit.edu": 2, "mednexus.org": 2}

# ACM DL 对非 ACM 论文给出 10.5555/ 前缀的替代键（实际身份另有正式 DOI），
# 采它会与正式 DOI 记录裂成两个身份——不取。
_NONCANONICAL_PREFIXES = ("10.5555/",)

# 出现在 DOI 之后、不属于 DOI 的渲染后缀（按长到短裁，循环防叠加如 ".full.pdf" 后再 "/pdf"）。
# ovid / lww 的杂志 slug 用 `~` 连接（`10.1097/shk.0000000000002921~phenotyping-…`）；
# `_reference` 是 Nature 系「引用导出 PDF」（<doi>_reference.pdf）。
_TRAILING_JUNK = ("/full.pdf", ".full.pdf", "/article-pdf", "/citedby", "/references",
                  "/abstract", "/article", "/figure", "/pdf", "/html", "/full", "/epdf",
                  ".pdf", ".html", ".short", "_reference")

# 形态已知的站点（host 已去 www.、小写）。含义见模块 docstring：名单外的站点不取。
_KNOWN_HOSTS = {
    "doi.org", "dx.doi.org",
    "link.springer.com",
    "academic.oup.com",
    "dl.acm.org",
    "frontiersin.org",
    "tandfonline.com",
    "medrxiv.org", "biorxiv.org", "techrxiv.org",
    "onlinelibrary.wiley.com",
    "journals.sagepub.com",
    "ovid.com", "journals.lww.com",
    "ebooks.iospress.nl",
    "ascopubs.org", "acpjournals.org", "ahajournals.org",
    "thieme-connect.com",
    "degruyter.com", "degruyterbrill.com",
    "worldscientific.com",
    "pubs.acs.org",
    "ai.nejm.org", "nejm.org", "evidence.nejm.org", "catalyst.nejm.org",
    "thelancet.com", "jamanetwork.com", "bmj.com",
    "spiedigitallibrary.org",
    "pubsonline.informs.org",
    "projecteuclid.org",
    "journals.plos.org",
    "karger.com", "liebertpub.com",
    "science.org", "spj.science.org", "mednexus.org",
    "journals.asm.org", "atsjournals.org",
    "future-science.com",
    "ekja.org", "ijccm.org", "jcsm.aasm.org", "prcp.psychiatryonline.org",
    "econtent.hogrefe.com",
    "epubs.siam.org", "direct.mit.edu",
    "digital-library.theiet.org",
    "morganclaypool.com", "aimspress.com",
    "jeit.ac.cn", "journal.bit.edu.cn", "lcjz.whuhzzs.com", "zhsszz.xml-journal.net",
}

# 子域形态的出版商家族：*.biomedcentral.com（BMC 系刊）、*.springeropen.com、
# *.onlinelibrary.wiley.com（Wiley 期刊子域）、*.ovid.com / *.lww.com。
_HOST_SUFFIXES = (".biomedcentral.com", ".springeropen.com", ".onlinelibrary.wiley.com",
                  ".ovid.com", ".lww.com")


def _known_host(host: str) -> bool:
    return host in _KNOWN_HOSTS or host.endswith(_HOST_SUFFIXES)


def doi_from_url(url: Optional[str]) -> Optional[str]:
    """从已知出版商 URL 里取 DOI；取不出（含站点未收录）返回 None，不抛异常。"""
    u = (url or "").strip()
    if not u:
        return None
    if "://" not in u and not u.startswith("//"):
        u = "//" + u              # 无 scheme 时让 urlsplit 认出 netloc
    try:
        sp = urlsplit(u)
    except Exception:
        return None
    # springer 整书 PDF 带 `#page=N` 章节锚：URL 指向整本书、条目是其中一章，
    # 抽出的书 DOI 与章不是同一身份——不取，交给联网按标题判。
    if (sp.fragment or "").lower().startswith("page="):
        return None
    host = (sp.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not _known_host(host):
        return None
    # 在**原始（编码）** path/query 里捕获 DOI，最后只解码捕获值：先 unquote 整串会把
    # DOI 里合法编码的保留字符（%3F→?、%23→#、%3D→=）变成 URL 结构、把 DOI 截成
    # 「看起来合法」的半截——违反本模块「宁可少取，不能取半截」的原则（R1 敌意审）。
    hay = (sp.path or "") + (("?" + sp.query) if sp.query else "")
    m = _DOI_RUN.search(hay)
    if not m:
        return None
    doi = m.group(0).split("~", 1)[0]           # ovid/lww：`~` 后是杂志 slug
    if host in ("doi.org", "dx.doi.org"):
        # doi.org 的 path 本身就是完整标识符，不是「DOI+渲染尾巴」的出版商复合路径：
        # DOI suffix 可以合法地以 .pdf 等结尾，不做出版商那套尾巴裁剪与段数截断。
        doi = doi.rstrip("/.")
    else:
        low = doi.lower()
        for junk in _TRAILING_JUNK:
            while low.endswith(junk):
                doi = doi[: -len(junk)]
                low = doi.lower()
        doi = doi.rstrip("/.")
        nsegs = _HOST_DOI_SEGMENTS.get(host)
        if nsegs:
            segs = doi.split("/")
            if len(segs) > nsegs:
                doi = "/".join(segs[:nsegs])
    # ACM DL 对非 ACM 论文给出 10.5555/ 前缀的替代键（实际身份另有正式 DOI）：
    # 只在 dl.acm.org 的已知形态下排除；doi.org 上的 10.5555 合法保留。
    if host == "dl.acm.org" and doi.lower().startswith(_NONCANONICAL_PREFIXES):
        return None
    try:
        doi = unquote(doi)          # 只解码捕获值（编码的保留字符现在属于 DOI 内容）
    except Exception:
        pass
    if re.fullmatch(r"10\.\d{4,9}/\S+", doi, re.I):
        # DOI 按规范大小写不敏感，库内主流形态是小写（Crossref/OpenAlex 均如此返回）；
        # 统一小写，避免同一篇从「URL 直取」与「联网补全」两条路径拿到两个身份键。
        return doi.lower()
    return None
