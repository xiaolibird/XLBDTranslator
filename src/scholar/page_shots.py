# -*- coding: utf-8 -*-
"""原文截图：把句级证据的页码锚渲染成 PDF 页面图，并按图注裁出论文的图/表。

为什么要有：句级证据是 agent 的**中文转述**，不是原文摘抄——「转述有没有失真」无法靠文本比对
回验（topics 防线保证 citekey 与原句存在，不保证转述准确，见 scholar-notes skill 的实测反例）。
截图把证据直接挂回原文版面：核数字、看表格、看图，一眼到位；也绕开文本抽取的双栏串行与
表格行列串位（脚本草稿系统性偏差的来源之一）。

三个不平凡的点：
  1. **页码口径**：札记里的页码可能是期刊印刷页（Mitra 2023 标的是 13–23，PDF 只有 11 页），
     也可能就是 PDF 页序。`PageMap` 先读 PDF 自带的页标签，再从页眉/页脚的数字推偏移，
     都不成才按 PDF 页序解释；超界返回 None，绝不「就近凑一页」。
  2. **图表裁剪**：按图注（Fig. N / Figure N / Table N / Box N）定位，图取图注上方的
     图形区，表取图注下方直到下一段正文。版面千奇百怪，所以**拿不准就退回整页**，
     并在返回值里标 `how`，调用方据此决定要不要提示「此为整页」。
  3. **幂等与体积**：文件名由 (citekey, 页, 标签) 决定论推出；已存在且不旧于 PDF 就跳过。
     JPEG 而非 PNG——论文页面是照片级连续色调 + 文字，120dpi JPEG q82 约 150–250KB，
     PNG 要 3–5 倍；全库数千页时差的是 GB 级。
"""
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ..utils.logger import get_logger

logger = get_logger(__name__)

PAGE_DPI = 120
CROP_DPI = 170          # 图表裁剪区域小，给高一点的分辨率才看得清坐标轴与表内数字
JPEG_QUALITY = 82
ASSET_DIR = "assets/shots"
# 裁剪算法一变就 +1：每篇目录下的 `.v` 记着生成它的版本，不一致则整篇强制重渲染。
# 没有它的话，改了算法重跑也只会命中旧缓存——错图永远留在库里。
SHOT_VERSION = "7"

_KINDS = {"fig": "Fig.", "table": "Table", "box": "Box", "algorithm": "Algorithm"}
_QUAL = r"(Extended\s+Data|Supplementary|Supplemental|Supp\.?|Suppl\.?|Appendix|扩展数据|补充材料|补充|附)?"
# 证据句里的标签：英文 Fig./Figure/Table/Box/Algorithm + 中文 图/表/算法；编号可带 S/A 前缀或节号（Table 2.2）
_LABEL_RE = re.compile(
    _QUAL + r"\s*(Fig(?:ure|\.)?|Table|Box|Algorithm|图|(?<![代列发报图词全量仪册录总据照理嘱验程线码引射数格达示明现述情面层头尾底顶行])表|算法)\s*\.?\s*([SA]?\.?\d+(?:\.\d+)?)"
    # 「算法 9 种」「表 3 个」「全表 6 行」「词表 1,258」是数量/大数不是编号
    r"(?!\d|[,，]\d|\s*(?:种|个|项|类|次|篇|条|张|组|步|层|倍|年|天|月|名|例|家|位|维|折|行|列|格|页|词|字|点|句|段|节|章|题|%|％))",
    re.I)
# 版面上的图注：必须在块首（或块内带明确标点的独立行）；编号后面要么是标点/竖线/换行，要么直接接首字母大写的标题词。
# 「Table 2 presents the F1…」「Tables 2 and 3 summarize…」是正文，不是图注（实测会被误配）。
_CAPTION_RE = re.compile(
    r"^\s*" + _QUAL + r"\s*(Fig(?:ure|\.)?|Table|Box|Algorithm)\s*\.?\s*([SA]?\.?\d+(?:\.\d+)?)[a-h]?"
    r"(?P<tail>[^\n]{0,24})", re.I)
_TOC_LINE_RE = re.compile(r"(?:\.\s*){3,}\d+\s*$|\.{2,}\s*\d+\s*$|…+\s*\d+\s*$")
_INLINE_CAP_PUNCT = re.compile(r"^\s*[:.|∣—–]")
_PROSE_TAIL = re.compile(
    r"^\s*(?:,|and\b|&|to\b|through\b|presents?\b|shows?\b|displays?\b|summari[sz]es?\b|reports?\b|"
    r"lists?\b|gives?\b|illustrates?\b|depicts?\b|compares?\b|provides?\b|contains?\b|"
    r"demonstrates?\b|indicates?\b|is\b|are\b|in\b|we\b|the\b|of\b|for\b|also\b)")
# ↑ 刻意**区分大小写**：正文里编号后接的是小写词（"Table 2 presents"），而不少投稿版/预印本的
#   图注是「Figure 1 The flowchart of…」——编号后无标点、直接接首字母大写的标题词。
# 动词永远列不全：真库 4,366 个被接受的图注块里有 46 个是「Figure 9 reveals / places / highlights /
# zooms into…」这类正文句（TabPFN-3.5 的 Fig. 9 因此被定位到引用它的那一页而不是图所在页）。
# 通则：编号后隔空白接**小写词**就是正文。豁免两种真图注：算法标题常是小写函数名
# （"Algorithm 1 sample-batch(D)"）；续表页眉 "Table 1 continued"。
_LOWER_TAIL = re.compile(r"^\s+(?!continued\b|cont\b)[a-z]{2,}\b")


# 编号后紧跟右括号或「(a) 小写词」也是正文引用：「(Tables 1 and Appendix Table 9) using…」
# 「Figure 3(a) shows a graphical model…」——被当成图注时，定位会停在引用它的那一页，真图注所在页
# 反而找不到（2026-09-22 抽样 349 个失败里亲眼看到两例）。
_PAREN_TAIL = re.compile(r"^(?:\s*\)|\s*\([a-z]\)\s+[a-z]{2,})")


_SUBCAP = re.compile(r"^\s*\(?[a-h]\)\s")


def _is_prose_mention(kind: str, tail: str) -> bool:
    if _PROSE_TAIL.match(tail or "") or _PAREN_TAIL.match(tail or ""):
        return True
    return not kind.lower().startswith("algorithm") and bool(_LOWER_TAIL.match(tail or ""))


def _norm(qual: str, kind: str, num: str) -> Tuple[str, str, str]:
    k = kind.lower()
    k = ("fig" if k.startswith("fig") or k == "图" else
         "table" if k in ("table", "表") else
         "algorithm" if k in ("algorithm", "算法") else "box")
    q = re.sub(r"\s+", " ", (qual or "").lower())
    q = ("ext" if q in ("extended data", "扩展数据") else
         "supp" if q.rstrip(".") in ("supplementary", "supplemental", "supp", "suppl", "appendix",
                                      "补充材料", "补充", "附") else "")
    n = re.sub(r"^([SA])\.", r"\1", num.upper())
    if not q and n[:1] in ("S", "A"):
        q = "supp"                       # Table S3 / Table A6 本身就是附录编号
    return q, k, n


def norm_label(label: str) -> Optional[Tuple[str, str, str]]:
    """'Fig. 2a' / '图2' / 'Extended Data Fig 1' / 'Table A6' → (限定, 类别, 编号)；认不出返回 None。"""
    m = _LABEL_RE.search(label or "")
    return _norm(m.group(1), m.group(2), m.group(3)) if m else None


def label_text(key: Tuple[str, str, str]) -> str:
    q, k, n = key
    return "{}{} {}".format({"ext": "Extended Data ", "supp": "Supplementary ", "": ""}[q], _KINDS[k], n)


def labels_in(text: str) -> List[str]:
    """从一句证据里抽出它提到的图表标签（去重保序），统一成英文规范写法。"""
    out, seen = [], set()
    for m in _LABEL_RE.finditer(text or ""):
        key = _norm(m.group(1), m.group(2), m.group(3))
        if key[2].lstrip("SA") in ("", "0"):
            continue
        if key not in seen:
            seen.add(key)
            out.append(label_text(key))
    return out


_PAGE_SEP = re.compile(r"[,，、;；]|\s+and\s+|\s*和\s*")
_PAGE_NOT_MAIN = re.compile(r"(?i)^\s*(supp|suppl|supplement|appendix|app\b|附|补充|ext|s\s*\d|§|sec|section|fig|table|图|表)")
_PAGE_RANGE = re.compile(r"(\d+)\s*[-–—~至]\s*(\d+)")


def parse_pages(page: Optional[str]) -> List[int]:
    """札记页码 → 正文页号列表。宁缺勿错：认不准的段落返回空，调用方就不限页、不出整页图。

    '16' → [16]；'15-16' / '17–18' → 区间（上限 6 页防误写）；'p.7' / '第4页' / 'R71' / 'e12' → 单页；
    '5, 7-8' → [5,7,8]（**逐段**解析：此前只看前两个数，会得出 [5,6,7]——多渲染没被引用的第 6 页、
    丢掉第 8 页）；'112-5' → [112..115]（缩写区间）；'241-259' → [241,259]（跨度大只取首尾）；
    'Supp Fig 20' / 'S3' / '§5.7' → []（补充材料页、节号不是正文页码——此前会去渲染正文第 20 页，
    还会把逐句出处的搜索锁在那一页。2026-09-21 对抗审核 F4，写法全部来自真库）。
    """
    if page is None:
        return []
    out: List[int] = []
    for seg in _PAGE_SEP.split(str(page)):
        seg = seg.strip()
        if not seg or _PAGE_NOT_MAIN.match(seg):
            continue
        seg = re.sub(r"(?i)^(pp?\.?|pages?|第)\s*", "", seg)
        m = _PAGE_RANGE.search(seg)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if hi < lo and len(m.group(2)) < len(m.group(1)):          # '112-5' = 112–115
                hi = int(m.group(1)[:-len(m.group(2))] + m.group(2))
            if lo < hi <= lo + 6:
                out.extend(range(lo, hi + 1))
            elif lo != hi:
                out.extend(sorted((lo, hi)))
            else:
                out.append(lo)
            continue
        if re.search(r"\d\.\d", seg):                                  # '5.7'：节号，不是页码
            continue
        nums = re.findall(r"\d+", seg)
        if nums:
            out.append(int(nums[0]))
    seen, uniq = set(), []
    for n in out:
        if n not in seen and n > 0:
            seen.add(n); uniq.append(n)
    return sorted(uniq)[:8]


# ---------------------------------------------------------------------------
# 页码口径
# ---------------------------------------------------------------------------

@dataclass
class PageMap:
    n_pages: int
    offset: int = 0              # 印刷页 = PDF 页序(1 起) + offset
    how: str = "pdf-order"       # label / header / pdf-order
    labels: Optional[Dict[int, int]] = None   # 印刷页 → PDF 页序(1 起)，来自 PDF 页标签

    def to_printed(self, pdf_index: int) -> int:
        """PDF 页序(1 起) → 印刷页（札记与引用定位符用的口径）。"""
        if self.labels:
            for printed, idx in self.labels.items():
                if idx == pdf_index:
                    return printed
        return pdf_index + self.offset

    def to_pdf(self, printed: int) -> Optional[int]:
        """印刷页 → PDF 页序(1 起)；落不到本 PDF 内返回 None。"""
        if self.labels and printed in self.labels:
            return self.labels[printed]
        idx = printed - self.offset
        return idx if 1 <= idx <= self.n_pages else None


def _edge_numbers(page) -> List[int]:
    """页眉/页脚区域里的独立整数（候选印刷页码）。"""
    h = page.rect.height
    out = []
    for x0, y0, x1, y1, txt, *_ in page.get_text("blocks"):
        if y1 < h * 0.09 or y0 > h * 0.91:
            for tok in re.findall(r"(?<![\d.\-/])\d{1,4}(?![\d.\-/])", txt):
                out.append(int(tok))
    return out


def build_page_map(doc, wanted: Optional[List[int]] = None) -> PageMap:
    """推断这份 PDF 的页码口径。`wanted` 是札记里出现过的页码，用来判断要不要找偏移。"""
    n = doc.page_count
    # 1) PDF 自带页标签（出版商 PDF 常有；arXiv 基本没有）
    labels = {}
    try:
        for i in range(n):
            lab = doc[i].get_label()
            if lab and lab.isdigit():
                labels.setdefault(int(lab), i + 1)
    except Exception:
        labels = {}
    if labels and any(k != v for k, v in labels.items()):
        return PageMap(n, 0, "label", labels)
    # 2) 札记页码都落在 PDF 页序内 → 先不急着找偏移；但若页眉页脚强烈指向某个偏移，仍以它为准
    votes: Dict[int, int] = {}
    for i in range(n):
        for num in set(_edge_numbers(doc[i])):
            off = num - (i + 1)
            # 负偏移只收 -1..-3：出版商下载时在正文前加的封面/条款页（Taylor & Francis 的 PDF 第 1 页
            # 是一张封面，印刷页 = PDF 页序 - 1）。此前只认 >= 0，这种 PDF 被当成「PDF 页序」，整篇差一页。
            if off >= -3:
                votes[off] = votes.get(off, 0) + 1
    # 札记页码**全部**超出 PDF 总页数 → 不可能是 PDF 页序，只在「能把全部页码落进本 PDF」的偏移里挑。
    # 实测 IEEE 扫描件（Chow 1970，6 页、印 41–46）：页眉只在 3 页上印了页码，而每页页脚的下载水印
    # 「Downloaded on … 2026 at 11:4…」凑出偏移 0 也得 3 票，平票按 |offset| 小取胜 → 落到 PDF 页序，
    # 41–46 全部截不到、退成全文检索。偏移 0 在这里本就不可能，先把它排除掉。
    if wanted and min(wanted) > n:
        fit = [(c, o) for o, c in votes.items()
               if o > 0 and all(1 <= w - o <= n for w in wanted)]
        if fit:
            c, o = max(fit, key=lambda t: (t[0], -t[1]))
            if c >= 2:
                return PageMap(n, o, "header")
    best = max(votes.items(), key=lambda kv: (kv[1], -abs(kv[0]))) if votes else (0, 0)
    need = max(2, (n + 1) // 2)             # 过半页面一致才采信，挡住「每页都印着年份 2023」
    if best[0] < 0 and best[1] >= need:
        # 封面页的对称判据（与下面 F6 同理）：札记里出现了等于 PDF 总页数的页码——印刷页到不了那么大
        # （最后一页的印刷页是 n + offset），只能是按 PDF 页序记的。
        if wanted and max(wanted) > n + best[0]:
            return PageMap(n, 0, "pdf-order(header-ignored)")
        return PageMap(n, best[0], "header")
    if best[0] > 0 and best[1] >= need:
        # 页眉说这份 PDF 印的是 2467–2476 页，札记却标着 1–9：那是 agent 用 Read 工具按 **PDF 页序**
        # 记的页码。只要札记页码全在 PDF 页序内、且有一个低于首个印刷页（印刷页不可能有它），就按
        # PDF 页序解释。此前 header 口径没有这条回退：要么全部落空（真库一篇 10 页 PDF，9 个页码
        # 全进「未能截到」），偏移小时更糟——自信地映到错页（对抗审核 F6）。
        if wanted and max(wanted) <= n and min(wanted) < 1 + best[0]:
            return PageMap(n, 0, "pdf-order(header-ignored)")
        return PageMap(n, best[0], "header")
    if wanted and max(wanted) > n and best[0] > 0 and best[1] >= 2:
        return PageMap(n, best[0], "header")   # 札记页码明显超界时放宽门槛
    return PageMap(n, 0, "pdf-order")


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------

def _save(pix, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.jpg")
    pix.save(str(tmp), jpg_quality=JPEG_QUALITY)
    tmp.replace(out)


def render_page(doc, pdf_index: int, out: Path, dpi: int = PAGE_DPI) -> Path:
    import fitz
    page = doc[pdf_index - 1]
    _save(page.get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72), alpha=False), out)
    return out


def _captions(page) -> List[Tuple[Tuple[str, str, str], "object"]]:
    """本页全部**真**图注：[(标签键, Rect)]。"""
    import fitz
    out = []
    dict_by_no = None
    for b in page.get_text("blocks"):
        if len(b) > 6 and b[6] != 0:          # 图像块
            continue
        txt = b[4] or ""
        first_line = txt.splitlines()[0] if txt else ""
        if re.match(r"^\s*(Tables|Figures|Figs)\b", txt):
            continue
        m = _CAPTION_RE.match(txt)
        if m and not _is_prose_mention(m.group(2), m.group("tail") or "") and not _TOC_LINE_RE.search(first_line):
            out.append((_norm(m.group(1), m.group(2), m.group(3)), fitz.Rect(b[:4])))
            continue
        # 块首是图例小字（如 ROME p.7 "Areas show 95% confidence intervals\nFigure 5: ..."）：
        # 仅当块内后续行存在带明确图注标点且非目录/正文的行时补认，并仅取该行及续行 bbox。
        if "\n" in txt and re.search(r"(?:Fig(?:ure|\.)?|Table|Box|Algorithm)\s*\.?\s*[SA]?\.?\d", txt, re.I):
            if dict_by_no is None:
                dict_by_no = {
                    db.get("number"): db
                    for db in page.get_text("dict").get("blocks", [])
                    if db.get("type") == 0
                }
            db = dict_by_no.get(b[5] if len(b) > 5 else None)
            dlines = (db or {}).get("lines") or []
            for li in range(1, len(dlines)):
                ln_txt = "".join(sp.get("text", "") for sp in dlines[li].get("spans", [])).strip()
                if not ln_txt or _TOC_LINE_RE.search(ln_txt) or re.match(r"^\s*(Tables|Figures|Figs)\b", ln_txt):
                    continue
                m2 = _CAPTION_RE.match(ln_txt)
                if not m2 or not _INLINE_CAP_PUNCT.match(m2.group("tail") or ""):
                    continue
                if _is_prose_mention(m2.group(2), m2.group("tail") or ""):
                    continue
                rect = fitz.Rect(dlines[li]["bbox"])
                for rln in dlines[li + 1:]:
                    rtxt = "".join(sp.get("text", "") for sp in rln.get("spans", [])).strip()
                    rm = _CAPTION_RE.match(rtxt)
                    if rm and _INLINE_CAP_PUNCT.match(rm.group("tail") or "") and not _is_prose_mention(rm.group(2), rm.group("tail") or ""):
                        break
                    rect |= fitz.Rect(rln["bbox"])
                out.append((_norm(m2.group(1), m2.group(2), m2.group(3)), rect))
    return out


def _caption_blocks(page, key, lenient: bool = False):
    """本页上与标签键匹配的图注块。

    严格：限定词必须完全一致（Table 1 / Supplementary Table 1 / Extended Data Table 1 三者不互通）。
    lenient：只允许**无限定词**请求（Table 1 / Fig. 7）回退到同号 Extended Data 图注；
    Supplementary/Extended Data 绝不回退到正文主图/主表（避免外部 SI 缺页时误截正文图）。
    """
    q, k, n = key
    return [r for (cq, ck, cn), r in _captions(page)
            if ck == k and cn == n and (cq == q or (lenient and q == "" and cq == "ext"))]


def _text_blocks(page):
    return [(__import__("fitz").Rect(b[:4]), b[4] or "") for b in page.get_text("blocks")
            if not (len(b) > 6 and b[6] != 0)]


def _full_caption(page, cap):
    """图注常被拆成多个文本块（换行/分栏）。把紧邻其下、左缘对齐的续行并进来。"""
    import fitz
    reg = fitz.Rect(cap)
    rest = sorted([r for r, _ in _text_blocks(page) if r.y0 >= cap.y1 - 2 and r != cap], key=lambda r: r.y0)
    for r in rest:
        if r.y0 - reg.y1 > 5 or abs(r.x0 - cap.x0) > 8 or r.width > cap.width * 1.3:
            break
        reg |= r
    return reg


def _is_prose(rect, text: str, col_width: float) -> bool:
    """成段正文：够宽、多行、以字母为主且有句读。表格单元格/坐标轴标注都不满足。"""
    t = (text or "").strip()
    if len(t) < 160 or rect.width < col_width * 0.6 or t.count("\n") < 2:
        return False
    letters = sum(ch.isalpha() or ch.isspace() for ch in t) / max(len(t), 1)
    return letters > 0.8 and len(re.findall(r"[.;,] ", t)) >= 3


def _stop_before(region, cap, page, others, below: bool, protect=None):
    """区域向下（或向上）延伸时，遇到别的图注或成段正文就截止。

    `protect`：首尾表线框出的范围。落在里面的文字是表格内容，哪怕长得像正文（一行里好几格带引用
    的长文字，字母占比高、标点多）也不算墙——否则表从那一行被拦腰截断（leon-tramontini26a Table 1）。
    """
    import fitz
    reg = fitz.Rect(region)
    walls = list(others) + [r for r, t in _text_blocks(page) if r != cap and _is_prose(r, t, reg.width)
                            and not (protect is not None and r.y0 >= protect.y0 - 2 and r.y1 <= protect.y1 + 2)]
    for w in walls:
        if _x_overlap(w, reg) <= 0:
            continue
        if below and w.y0 >= cap.y1 and w.y0 < reg.y1:
            reg.y1 = min(reg.y1, w.y0 - 2)
        if (not below) and w.y1 <= cap.y0 and w.y1 > reg.y0:
            reg.y0 = max(reg.y0, w.y1 + 2)
    return reg


def _widen(region, cap, page, others):
    """检测到的区域常比实际版面窄一圈（宽表右侧几列、图左缘的子图标号、紧贴表顶的表头行）。

    只并入**紧贴**区域（间隙 < 10pt，小于常见栏间距）且**纵向完全落在区域内**的文字块与线条——
    相邻栏的正文段落通常比图表高、不会完全落在区域纵向范围内，因而不会被拉进来；成段正文与
    别的图注一律不并。纵向只向「远离图注」的一侧补一行以内（表头行/末行）。
    """
    import fitz
    reg = fitz.Rect(region)
    items = [(r, t) for r, t in _text_blocks(page)]
    items += [(fitz.Rect(d["rect"]), "") for d in page.get_drawings()]
    for _ in range(3):                                   # 并入后边界变了，再看一轮
        grew = False
        for r, t in items:
            if r.get_area() > page.rect.get_area() * 0.5 or any(r == o for o in others) or r == cap:
                continue
            if t and _is_prose(r, t, reg.width):
                continue
            inside_y = r.y0 >= reg.y0 - 2 and r.y1 <= reg.y1 + 2
            touch_x = (0 <= reg.x0 - r.x1 < 10) or (0 <= r.x0 - reg.x1 < 10) or \
                      (_x_overlap(r, reg) > 0 and (r.x0 < reg.x0 - 1 or r.x1 > reg.x1 + 1))
            if inside_y and touch_x and r.width < page.rect.width * 0.95:
                new = reg | r
                if new != reg:
                    reg, grew = new, True
        if not grew:
            break
    cap_below = cap.y0 >= region.y0 + region.height * 0.5
    for r, t in items:                                   # 远离图注一侧：紧贴的一行（≤ 16pt 高）
        if t and not _is_prose(r, t, reg.width) and r.height <= 16 and _x_overlap(r, reg) > r.width * 0.5 \
                and not any(r == o or r.intersects(o) for o in others) and not _CAPTION_RE.match(t):
            if cap_below and 0 <= reg.y0 - r.y1 < 6:
                reg.y0 = r.y0
            if (not cap_below) and 0 <= r.y0 - reg.y1 < 6:
                reg.y1 = r.y1
    return reg


def _x_overlap(a, b) -> float:
    return max(0.0, min(a.x1, b.x1) - max(a.x0, b.x0))


def _detect_tables(page, **kw):
    import fitz
    try:
        found = page.find_tables(**kw).tables
    except Exception:
        return []
    area = page.rect.get_area()
    out = []
    for t in found:
        r = fitz.Rect(t.bbox)
        if t.row_count >= 2 and t.col_count >= 2 and r.get_area() < area * 0.8:
            out.append(r)
    return out


def _match_tables(caps, tables):
    """把表注配给表格。先整页推断口径（表注在上/在下），再按间距贪心配对。

    口径必须整页一致地推：Scientific Reports 的表注在表**下方**，逐个取最近会把
    「Table 1 的表注」配给紧随其后的 Table 2 的表（2026-09-20 实测 che2018 p.8）。
    """
    best = {}
    for orient in ("cap_above", "cap_below"):
        pairs = []
        for ci, c in enumerate(caps):
            for ti, t in enumerate(tables):
                gap = (t.y0 - c.y1) if orient == "cap_above" else (c.y0 - t.y1)
                if -6 <= gap <= 70 and _x_overlap(c, t) > min(c.width, t.width) * 0.3:
                    pairs.append((gap, ci, ti))
        used_c, used_t, got, cost = set(), set(), {}, 0.0
        for gap, ci, ti in sorted(pairs):
            if ci in used_c or ti in used_t:
                continue
            used_c.add(ci); used_t.add(ti); got[ci] = ti; cost += max(gap, 0)
        if (len(got), -cost) > (len(best.get("m", {})), -best.get("cost", 1e9)) or not best:
            best = {"m": got, "cost": cost, "orient": orient}
    return best.get("m", {}), best.get("orient", "cap_above")


def _rule_table(page, cap, other_caps):
    """三线表兜底：表注旁一组等宽的长横线，首尾之间就是表。"""
    import fitz
    rules = []
    for d in page.get_drawings():
        r = fitz.Rect(d["rect"])
        # 横线必须在表注**正上/正下方**（盖住表注中点，或与表注横向重叠过半）：并排两张表时，
        # 只按纵向取最近会把左表的表注配给右表的线（um25a Table 27 | Table 28，裁出来是右表 +
        # 被截断的左表）。
        mid = (cap.x0 + cap.x1) / 2
        if r.height < 2.5 and r.width > max(80, cap.width * 0.5) and \
                (r.x0 <= mid <= r.x1 or _x_overlap(r, cap) > cap.width * 0.5):
            rules.append(r)
    if not rules:
        return None
    for below in (True, False):
        near = sorted([r for r in rules if (r.y0 >= cap.y1 - 3 if below else r.y1 <= cap.y0 + 3)],
                      key=lambda r: r.y0 if below else -r.y0)
        if not near or abs((near[0].y0 - cap.y1) if below else (cap.y0 - near[0].y1)) > 40:
            continue
        first = near[0]
        group = [r for r in near if abs(r.x0 - first.x0) < 15 and abs(r.x1 - first.x1) < 15]
        for oc in other_caps:                       # 别越过下一个图注
            group = [r for r in group if (r.y0 < oc.y0 if below and oc.y0 > cap.y1 else True)
                     and (r.y1 > oc.y1 if (not below) and oc.y1 < cap.y0 else True)]
        if len(group) >= 2:
            # 不能用 `reg |= r`：画线命令画出的表线高度为 0，fitz 把它当空矩形、求并时直接忽略——
            # 三条 booktabs 线并出来还是第一条线，随后被「区域过小」判失败。LaTeX 出的 ML 论文
            # 几乎全是这种表（2026-09-21 用 TabPFN-3.5 的 Table 2–5 查出）。
            return fitz.Rect(min(r.x0 for r in group), min(r.y0 for r in group),
                             max(r.x1 for r in group), max(r.y1 for r in group))
    return None


def _hrules(page, min_w: float = 80):
    """页上的长横线（booktabs 表线 / 算法框线）。高度可以是 0（画线命令），所以只看宽高，不做求并。"""
    import fitz
    out = []
    for d in page.get_drawings():
        r = fitz.Rect(d["rect"])
        if r.height < 2.5 and r.width > min_w:
            out.append(r)
    return out


def _algorithm_region(page, cap, others):
    """算法框：LaTeX 的 algorithm / algorithm2e「ruled」样式是三条等宽横线——顶线、标题下的中线、底线，
    伪代码夹在中线与底线之间。按线定界，不靠「找图形」：伪代码是纯文字，此前一律被当成图去找图形区，
    68 个算法框全部退回整页（2026-09-22 诊断）。没有这组线（编号列表式的伪代码）返回 None，交给原逻辑。
    """
    import fitz
    rules = [r for r in _hrules(page, 60) if _x_overlap(r, cap) > min(r.width, cap.width) * 0.5]
    mid = [r for r in rules if -3 <= r.y0 - cap.y1 <= 14]
    if not mid:
        return None
    m = min(mid, key=lambda r: r.y0)
    same = [r for r in rules if abs(r.x0 - m.x0) < 15 and abs(r.x1 - m.x1) < 15]
    top = [r for r in same if -3 <= cap.y0 - r.y1 <= 14]
    below = sorted([r for r in same if r.y0 > m.y1 + 12], key=lambda r: r.y0)
    for oc in others:                                  # 底线不许越过下一个图注
        below = [r for r in below if not (oc.y0 > m.y1 and r.y0 > oc.y0)]
    if not below:
        return None
    bot = below[0]
    y0 = min(r.y0 for r in top) if top else cap.y0
    # 横向要同时盖住标题：有的排版标题比框线向左伸出（chauhan2024 的标题从 x=57 起、框线从 118 起，
    # 只按框线裁会把「Algorithm 1」切掉半截）
    return fitz.Rect(min(m.x0, bot.x0, cap.x0), y0 - 1, max(m.x1, bot.x1, cap.x1), bot.y1 + 1)


def find_figure_bbox(page, label: str):
    """按图注定位图/表/Box/算法的版面区域。返回 (fitz.Rect | None, how)。

    how: 'caption+graphics' 图注 + 图形区 / 'caption+table' 图注 + 检测到的表 /
         'caption+rules' 三线表兜底 / 'box' 有底色的整框 / 'not-found'。
    拿不准就返回 (None, 'not-found')，调用方退回整页——错裁比不裁危险，它会让人核错对象。
    """
    import fitz
    key = norm_label(label)
    if not key:
        return None, "not-found"
    caps_all = _captions(page)
    mine = _caption_blocks(page, key)
    lenient = False
    if not mine:
        mine, lenient = _caption_blocks(page, key, lenient=True), True
    if not mine:
        return None, "not-found"
    cap0 = mine[0]
    kind = key[1]
    pr = page.rect
    others = [r for _, r in caps_all if r != cap0]
    cap = _full_caption(page, cap0) if kind != "box" else cap0
    for o in others:                              # 续行不许并过下一个图注
        if o.y0 >= cap0.y1 and o.y0 < cap.y1:
            cap.y1 = o.y0 - 2
    gfx = []
    for d in page.get_drawings():
        r = fitz.Rect(d["rect"])
        if r.width > 4 and r.height > 4 and r.get_area() < pr.get_area() * 0.9:
            gfx.append(r)
    for img in page.get_images(full=True):
        try:
            gfx.extend(fitz.Rect(r) for r in page.get_image_rects(img[0]))
        except Exception:
            pass
    blocks = [fitz.Rect(b[:4]) for b in page.get_text("blocks") if not (len(b) > 6 and b[6] != 0)]

    if kind == "table":
        tcaps = [r for (q, k, n), r in caps_all if k == "table"]
        region, how, ruled, flip = None, "not-found", None, None
        for kw in ({}, {"horizontal_strategy": "lines", "vertical_strategy": "text"}):
            tabs = _detect_tables(page, **kw)
            if not tabs:
                continue
            m, orient = _match_tables(tcaps, tabs)
            ci = tcaps.index(cap0)
            if ci in m:
                region, how = fitz.Rect(tabs[m[ci]]) | cap, "caption+table"
                break
            # 整页口径配不上这一个：同一页上「表注在上」与「表注在下」的表可以混排（heile26a p.8：
            # 左栏表注在下、右栏表注在上）。只在**没被整页配对占用**的表里按反方向找，整页口径照旧优先。
            used = set(m.values())
            alt = []
            for ti, t in enumerate(tabs):
                if ti in used:
                    continue
                gap = (cap0.y0 - t.y1) if orient == "cap_above" else (t.y0 - cap0.y1)
                if -6 <= gap <= 40 and _x_overlap(cap0, t) > min(cap0.width, t.width) * 0.5:
                    alt.append((gap, ti))
            if alt and flip is None:
                flip = fitz.Rect(tabs[min(alt)[1]]) | cap
            # （试过、撤掉了）检出的表框把表注自己也包进去时，拿表注把框切成两截、取大的那截当表：
            # 真库 102 个这类失败能救回 29 个，但抽 9 张亲眼看有 4 张是错的——会把表注包进去的框本身
            # 就是过度检出（连带下面整张折线图、横排表旁的整页正文）。错裁比不裁危险，继续退回整页。
        if region is None:
            rt = _rule_table(page, cap, others)
            if rt is not None:
                region, how, ruled = rt | cap, "caption+rules", rt
            elif flip is not None:                 # 前两条都不中，才用反方向配上的那张表
                region, how = flip, "caption+table(flip)"
            else:
                return None, "not-found"
        below = region.y1 > cap.y1 + 4
        region = _stop_before(region, cap, page, others, below=below, protect=ruled) | cap
        if region.height < cap.height + 30:       # 只裁到表注本身（无线表没检出）→ 交给整页兜底
            return None, "not-found"
        # 有表线的表，底边（表注在下时是顶边）以**最外一条表线**为准：检测到的表格区域常多带一行
        # 紧随其后的小节标题（太短，不算成段正文，_stop_before 挡不住；serrano2026 p.7 实测）。
        hr = [fitz.Rect(d["rect"]) for d in page.get_drawings()]
        # 不能用 r.intersects：画线命令画出的表线高度为 0，fitz 视空矩形与任何东西都不相交
        hr = [r for r in hr if r.height < 2.5 and r.width > region.width * 0.35
              and _x_overlap(r, region) > 0 and region.y0 - 2 <= r.y0 and r.y1 <= region.y1 + 2]
        if len(hr) >= 2:
            if below and region.y1 - max(r.y1 for r in hr) > 10:
                region.y1 = max(r.y1 for r in hr) + 4
            if (not below) and min(r.y0 for r in hr) - region.y0 > 10:
                region.y0 = min(r.y0 for r in hr) - 4
        for t in blocks:                          # 表脚注：紧贴表底的小字块
            if 0 <= t.y0 - region.y1 < 10 and _x_overlap(t, region) > t.width * 0.6 and t.height < 60 \
                    and not any(t == o for o in others):
                region |= t
    elif kind == "algorithm" and _algorithm_region(page, cap0, others) is not None:
        region, how = _algorithm_region(page, cap0, others), "algorithm-rules"
        if region.height < 36:
            return None, "not-found"
    elif kind in ("fig", "algorithm"):
        def grow(side_above: bool):
            pool = ([r for r in gfx if r.y1 <= cap.y0 + 6] if side_above else
                    [r for r in gfx if r.y0 >= cap.y1 - 6])
            # 同栏或跨栏的图形才算；页眉装饰线之类与图注不相干的不要
            pool = [r for r in pool if _x_overlap(r, cap) > 0 or r.width > pr.width * 0.5]
            pool.sort(key=(lambda r: -r.y1) if side_above else (lambda r: r.y0))
            if not pool:
                return None
            edge = pool[0].y1 if side_above else pool[0].y0
            dist = abs((cap.y0 - edge) if side_above else (edge - cap.y1))
            if dist > 60:
                # 离图注太远，多半不是它的图——除非隔在中间的全是子图小标题「(a) … (b) …」
                # （MoE-Health Fig. 3、CANDOR Fig. 5：子图各带一段说明，总图注在最下面）
                lo, hi = (edge, cap.y0) if side_above else (cap.y1, edge)
                between = [t for r_, t in _text_blocks(page)
                           if r_.y0 >= lo - 2 and r_.y1 <= hi + 2 and _x_overlap(r_, cap) > 0 and r_ != cap0]
                if not (dist <= 180 and between and all(_SUBCAP.match(t) for t in between)):
                    return None
                relaxed.append(True)
            reg = fitz.Rect(pool[0])
            for r in pool[1:]:
                gap = (reg.y0 - r.y1) if side_above else (r.y0 - reg.y1)
                if gap < 40:
                    reg |= r
            for oc in others:                      # 不越过别的图注
                if side_above and oc.y1 <= cap.y0 and oc.y1 > reg.y0 and _x_overlap(oc, reg) > 0:
                    reg.y0 = oc.y1 + 2
                if (not side_above) and oc.y0 >= cap.y1 and oc.y0 < reg.y1 and _x_overlap(oc, reg) > 0:
                    reg.y1 = oc.y0 - 2
            return reg
        relaxed: List[bool] = []

        def side():
            # 侧栏图注（npj / bioRxiv 常见）：图在图注左边或右边、纵向与图注重叠
            def beside(r):
                return (_x_overlap(r, cap) <= 0 and (0 <= r.x0 - cap.x1 < 40 or 0 <= cap.x0 - r.x1 < 40)
                        and min(r.y1, cap.y1) - max(r.y0, cap.y0) > min(r.height, cap.height) * 0.5)
            pool = [r for r in gfx if r.width > 20 and r.height > 20 and beside(r)]
            if not pool:
                return None
            reg = fitz.Rect(max(pool, key=lambda r: r.get_area()))
            on_right = reg.x0 >= cap.x1 - 1
            for _ in range(4):
                for r in gfx:
                    if (r.x0 >= cap.x1 - 1) == on_right and r.intersects(reg + (-40, -40, 40, 40)) \
                            and _x_overlap(r, cap) <= 0:
                        reg |= r
            # 这片图形若紧挨着别的图注，它是别的图（双栏页里另一栏的图）
            for oc in others:
                if _x_overlap(oc, reg) > oc.width * 0.5 and (0 <= oc.y0 - reg.y1 < 60 or 0 <= reg.y0 - oc.y1 < 60):
                    return None
            return reg

        region, how = grow(True) or grow(False), "caption+graphics"   # 多数期刊图注在图下；JMIR 等在图上
        if region is not None and relaxed:
            how = "caption+graphics(subcap)"
        if region is None:
            region, how = side(), "caption+graphics(side)"                # npj / bioRxiv 侧栏图注
        if region is None:
            return None, "not-found"
        for t, txt in _text_blocks(page):          # 坐标轴/图例等图内文字
            # 文字环绕排版时，旁边那栏正文会与图形区相交——成段正文不是图的一部分（cornelis2026 Fig.1）
            if t.intersects(region) and t.height < region.height and not any(t == o for o in others) \
                    and not _is_prose(t, txt, region.width) and t != cap0:
                region |= t
        region |= cap
    else:                                          # Box：标题块所在的有底色矩形
        holders = [r for r in gfx if r.contains(cap0) and r.get_area() > cap0.get_area() * 4]
        if not holders:
            return None, "not-found"
        region = min(holders, key=lambda r: r.get_area())
        how = "box"
    # 算法框的四边已由框线定死；子图放宽/侧栏两条路径是 2026-09-22 新加的，外扩在双栏页上会连锁
    # 吞进另一栏（mandyam26a Fig. 5 把右栏正文整栏截了进来）——这三种都不外扩。
    if kind != "box" and not how.startswith("algorithm") and "(" not in how:
        region = _widen(region, cap, page, others)
    region = (region + (-8, -8, 8, 8)) & pr
    for o in others:                               # 8pt 留白不许压进紧随其后的下一个图注
        if _x_overlap(o, region) > 0 and o.y0 >= cap.y1 and region.y0 < o.y0 < region.y1:
            region.y1 = o.y0 - 1
    if region.get_area() < pr.get_area() * 0.02 or region.height < 36:
        return None, "not-found"
    return region, how + ("(lenient)" if lenient else "")


def _big_gfx(page, frac: float = 0.03):
    import fitz
    pr = page.rect
    out = []
    for d in page.get_drawings():
        r = fitz.Rect(d["rect"])
        if r.get_area() > pr.get_area() * frac and r.get_area() < pr.get_area() * 0.95:
            out.append(r)
    for img in page.get_images(full=True):
        try:
            out.extend(fitz.Rect(r) for r in page.get_image_rects(img[0])
                       if fitz.Rect(r).get_area() > pr.get_area() * frac)
        except Exception:
            pass
    return out


def find_figure_cross_page(doc, pdf_index: int, label: str):
    """图与图注被排在相邻两页：图注在页首、图在上一页（npj 常见整页图 + 下页图注），或图注在页尾、
    图在下一页。返回 (邻页页序, 图区域, 图注区域) 或 None。

    只在同页定位失败后才调用。三道闸，缺一不认：①图注这一页、图注靠邻页那一侧**没有**大图形；
    ②邻页的大图形合计占页面 ≥ 20%；③邻页这片图形旁边**没有**别的图注（否则它是别的图）。
    """
    import fitz
    key = norm_label(label)
    if not key or key[1] != "fig":
        return None
    # 扫描件整篇不做：每页都是一张整页图，「邻页的大图形」永远成立（1975 年打字稿报告抽 13 张错 5 张）
    full = 0
    for i in range(doc.page_count):
        pg_ = doc[i]
        if any(r.get_area() > pg_.rect.get_area() * 0.7 for r in _big_gfx(pg_, 0.5)):
            full += 1
    if full >= max(3, doc.page_count * 0.6):
        return None
    page = doc[pdf_index - 1]
    # 跨页是新路径，限定词必须完全一致：Supplementary Fig. 3 不许配给正文 Fig. 3
    mine = [r for (cq, ck, cn), r in _captions(page) if (cq, ck, cn) == key]
    if not mine:
        return None
    cap = _full_caption(page, mine[0])
    H = page.rect.height
    at_top, at_bottom = cap.y0 < H * 0.3, cap.y1 > H * 0.7
    here = _big_gfx(page)
    for nb, cond in ((pdf_index - 1, at_top), (pdf_index + 1, at_bottom)):
        if not cond or not (1 <= nb <= doc.page_count):
            continue
        near = [r for r in here if (r.y1 <= cap.y0 if nb < pdf_index else r.y0 >= cap.y1)]
        if near:                                   # 图注这一页、朝邻页那一侧就有图：不是跨页
            continue
        npg = doc[nb - 1]
        big = _big_gfx(npg)
        if not big:
            continue
        reg = fitz.Rect(big[0])
        for r in big[1:]:
            reg |= r
        if reg.get_area() < npg.rect.get_area() * 0.2:
            continue
        # 邻页上只要有任何图注/表注，它的图就归那个图注——真正的跨页图，那一页只有图、没有图注
        # （npj 整页图 + 下页图注；Nature 投稿版整页图）。只查「紧挨着」不够：bioRxiv 上一页的图注
        # 常与图隔着一段，照样被错拼过来（2026-09-22 抽 9 张错 2 张）。
        if any(k in ("fig", "table") for (_, k, _), _r in _captions(npg)):
            continue
        # 那片「大图形」里有成段正文 = 扫描页（整页是一张图，OCR 文字层铺满）：不是图
        # （老式打字稿报告每页都是整页扫描图，抽 9 张错 3 张）。
        if sum(1 for t, txt in _text_blocks(npg) if t.intersects(reg) and _is_prose(t, txt, reg.width * 0.5)) >= 2:
            continue
        for t, txt in _text_blocks(npg):           # 图内文字（坐标轴、图例）
            if t.intersects(reg) and not _is_prose(t, txt, reg.width):
                reg |= t
        return nb, (reg + (-6, -6, 6, 6)) & npg.rect, (cap + (-6, -6, 6, 6)) & page.rect
    return None


def render_figure(doc, pdf_index: int, label: str, out: Path, dpi: int = CROP_DPI):
    """裁出图/表；定位失败返回 (None, 'not-found')，不落盘。图与图注跨页时把两块竖向拼成一张。"""
    import fitz
    page = doc[pdf_index - 1]
    rect, how = find_figure_bbox(page, label)
    if rect is not None:
        _save(page.get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72), clip=rect, alpha=False), out)
        return out, how
    xp = find_figure_cross_page(doc, pdf_index, label)
    if xp is None:
        return None, how
    nb, freg, creg = xp
    from PIL import Image
    mat = fitz.Matrix(dpi / 72, dpi / 72)
    ims = []
    for pg, clip in ((doc[nb - 1], freg), (page, creg)):
        pix = pg.get_pixmap(matrix=mat, clip=clip, alpha=False)
        ims.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    W = max(im.width for im in ims)
    canvas = Image.new("RGB", (W, sum(im.height for im in ims) + 12), "white")
    y = 0
    for im in ims:                                 # 图在上、图注在下，与版面阅读顺序一致
        canvas.paste(im, ((W - im.width) // 2, y))
        y += im.height + 12
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.jpg")
    canvas.save(str(tmp), quality=JPEG_QUALITY)
    tmp.replace(out)
    return out, "cross-page"


def _find_label_match(doc, label: str, hint: Optional[int] = None) -> Optional[Tuple[int, Tuple[str, str, str], bool]]:
    """图注定位：返回 (pdf_index(1 起), 实际命中的规范图注键 (q, k, n), 是否宽松命中) 或 None。"""
    key = norm_label(label)
    if not key:
        return None
    q, k, n = key
    order = list(range(1, doc.page_count + 1))
    if hint:
        order.sort(key=lambda i: (abs(i - hint), i))
    for lenient in (False, True):
        for i in order:
            for cq, ck, cn in (item[0] for item in _captions(doc[i - 1])):
                if ck == k and cn == n and (cq == q or (lenient and q == "" and cq == "ext")):
                    return i, (cq, ck, cn), lenient
    return None


def find_label_page(doc, label: str, hint: Optional[int] = None) -> Optional[int]:
    """图注在哪一页（PDF 页序，1 起）。先看 hint 页及其前后一页——图常被排到引用它的下一页。"""
    m = _find_label_match(doc, label, hint)
    return m[0] if m else None


# ---------------------------------------------------------------------------
# 面向调用方：一篇论文要哪些截图
# ---------------------------------------------------------------------------

def shot_name(citekey: str, printed: int, label: str = "", tag: str = "") -> str:
    safe = re.sub(r"[^\w.-]+", "_", citekey, flags=re.U)
    suf = "_" + tag if tag else ""
    if label:
        q, k, num = norm_label(label)
        return "{}/{}{}{}{}.jpg".format(safe, q, k, num, suf)
    return "{}/p{:04d}{}.jpg".format(safe, printed, suf)


def pdf_tag(pdf_path: Path) -> Tuple[List[int], str]:
    """PDF 指纹 [size, mtime_ns] 与它的 6 位短标记。同一 citekey 可能对应两份 PDF（同一篇在两个
    月份桶里各读过一次，甚至是期刊版与 arXiv 版），凡按 citekey 落盘的派生物都要靠它区分。"""
    import hashlib
    st = Path(pdf_path).stat()
    fp = [st.st_size, st.st_mtime_ns]
    return fp, hashlib.sha1("{}:{}".format(*fp).encode()).hexdigest()[:6]


_TAGGED = re.compile(r"_[0-9a-f]{6}\.jpg$")


def _tag_referenced_by_notes(cdir: Path, tag: str, bare_owner: bool) -> bool:
    """检查这个 tag（或其独占的裸名图）是否仍被现行札记或主题页引用。"""
    if cdir.parent.name != "shots" or cdir.parent.parent.name != "assets":
        return False
    notes_dir = cdir.parent.parent.parent
    if not notes_dir.is_dir():
        return False
    prefix = "assets/shots/{}/".format(cdir.name)
    tag_pat = re.compile(r"{}(?:q_{}_|[^/\)\s]+_{}\.jpg)".format(re.escape(prefix), re.escape(tag), re.escape(tag)))
    bare_pat = re.compile(r"{}(?!q_)(?:(?!_[0-9a-f]{{6}}\.jpg)[^/\)\s])+\.jpg".format(re.escape(prefix))) if bare_owner else None
    md_files = list(notes_dir.glob("科研札记_*.md"))
    topics_dir = notes_dir / "topics"
    if topics_dir.is_dir():
        md_files.extend(topics_dir.rglob("*.md"))
    for md in md_files:
        try:
            txt = md.read_text("utf-8")
        except Exception:                                    # noqa: BLE001
            continue
        if prefix not in txt:
            continue
        if tag_pat.search(txt) or (bare_pat is not None and bare_pat.search(txt)):
            return True
    return False


def _reap_stale_tags(cdir: Path, mytag: str, pdf_path: Path) -> None:
    """登记「这个标记是哪份 PDF 的」，顺手回收已经没有主的标记名下的文件。

    指纹 = size + mtime：PDF 被重新下载、或搬到时间戳粒度更粗的盘上，标记就变了。缓存文件名本身
    带标记，清理又只认当前标记——旧标记的 `passages.<旧>.json`、`q_<旧>_*.jpg`、`*_<旧>.jpg`
    永远没人删（对抗审核 F8）。判「没有主」要保守：登记过的那份 PDF 不在了，或者它现在的指纹
    已经不是这个标记；没登记过的标记一律不碰；若仍有现行札记/主题页引用该 tag，同样保留以防断链。
    """
    import json
    f = cdir / "tags.json"
    try:
        reg = json.loads(f.read_text("utf-8")) if f.exists() else {}
    except Exception:
        reg = {}
    changed = reg.get(mytag) != str(pdf_path)
    reg[mytag] = str(pdf_path)
    owner = cdir / ".pdf"
    for tag, path in list(reg.items()):
        if tag == mytag:
            continue
        try:
            alive = Path(path).is_file() and pdf_tag(Path(path))[1] == tag
        except OSError:
            alive = False
        if alive:
            continue
        is_owner = owner.is_file() and owner.read_text().strip() == tag
        if _tag_referenced_by_notes(cdir, tag, is_owner):
            continue
        for old in list(cdir.glob("q_{}_*.jpg".format(tag))) + list(cdir.glob("*_{}.jpg".format(tag))) + \
                [cdir / "passages.{}.json".format(tag), cdir / ".v_{}".format(tag)]:
            if old.is_file():
                old.unlink()
        if is_owner:                                           # 裸名的主没了且无引用：裸名图一并收走，让位
            for old in cdir.glob("*.jpg"):
                if not old.name.startswith("q_") and not _TAGGED.search(old.name):
                    old.unlink()
            for meta in (owner, cdir / ".v"):
                if meta.is_file():
                    meta.unlink()
        reg.pop(tag)
        changed = True
    if changed:
        cdir.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(reg, ensure_ascii=False), "utf-8")
        tmp.replace(f)


def _owner_tag(cdir: Path, tag: str) -> str:
    """这个 citekey 目录里不带后缀的文件名（p0016.jpg / fig2.jpg）归哪份 PDF 所有。

    第一份来的 PDF 占用裸名（绝大多数论文只有一份 PDF，文件名保持好读）；之后来的**另一份** PDF
    一律用带指纹后缀的名字。此前整页图/图表图按 citekey 共用裸名，而陈旧判据是「图比 PDF 旧」——
    图刚渲染过、永远比两份 PDF 都新——于是后一份 PDF 静默复用前一份渲染的图，回执和 md 都显示
    成功，图却来自另一个版本（对抗审核 F3；真库 choi2020Learning 的 AAAI 版与 arXiv 版共用 5 张）。
    """
    f = cdir / ".pdf"
    try:
        owner = f.read_text().strip()
    except OSError:
        owner = ""
    if not owner:
        cdir.mkdir(parents=True, exist_ok=True)
        f.write_text(tag)
        owner = tag
    return owner


def shots_for_paper(pdf_path: Path, citekey: str, highlights: List[dict], out_root: Path,
                    force: bool = False, page_map: Optional[PageMap] = None) -> Dict[str, dict]:
    """渲染一篇论文被证据引用到的全部页面与图表。

    返回 {相对路径: {"kind": page|figure, "printed": 16, "pdf_page": 4, "label": "Fig. 2", "how": ...}}；
    另有键 "_map" 记页码口径、"_missing" 记落不到 PDF 内的页码/找不到的图表（供回执如实上报）。
    """
    import fitz
    pdf_path = Path(pdf_path)
    out: Dict[str, dict] = {}
    missing: List[str] = []
    wanted_pages: List[int] = []
    wanted_labels: List[Tuple[str, Optional[int]]] = []
    for h in highlights:
        pages = parse_pages(h.get("page") or h.get("pages"))
        wanted_pages.extend(pages)
        for lab in labels_in(h.get("text") or ""):
            wanted_labels.append((lab, pages[0] if pages else None))
    if not wanted_pages and not wanted_labels:
        return {"_map": {"how": "none"}, "_missing": []}
    cdir = out_root / shot_name(citekey, 1).split("/")[0]
    _, mytag = pdf_tag(pdf_path)
    _reap_stale_tags(cdir, mytag, pdf_path)
    tag = "" if _owner_tag(cdir, mytag) == mytag else mytag       # 裸名归第一份 PDF，另一份带后缀
    vfile = cdir / (".v_" + tag if tag else ".v")
    if not force and (not vfile.exists() or vfile.read_text().strip() != SHOT_VERSION):
        force = True
        if vfile.parent.is_dir():                 # 旧版本的整页图/图表图清掉，免得留下不再被引用的错图
            # 逐句出处图（q_*）不归这里管：它们有自己的版本戳 PASSAGE_VERSION 与缓存。这里一并删掉的话，
            # passages 缓存仍记着「这句已命中」→ 不重算 → 返回时又因文件不在被滤掉：那一句的出处图
            # 静默消失且永不自愈（2026-09-21 对抗审核 F1；升一次 SHOT_VERSION 就是全库 1.5 万张）。
            for old in vfile.parent.glob("*.jpg"):
                mine = old.name.endswith("_{}.jpg".format(tag)) if tag else not _TAGGED.search(old.name)
                if mine and not old.name.startswith("q_"):       # 只清**这份 PDF** 名下的图
                    old.unlink()
    with fitz.open(str(pdf_path)) as doc:
        pm = page_map or build_page_map(doc, wanted_pages)
        stale_before = pdf_path.stat().st_mtime
        for printed in sorted(set(wanted_pages)):
            idx = pm.to_pdf(printed)
            if idx is None:
                missing.append("p.{}".format(printed))
                continue
            rel = shot_name(citekey, printed, tag=tag)
            dst = out_root / rel
            if force or not dst.exists() or dst.stat().st_mtime < stale_before:
                render_page(doc, idx, dst)
            out[rel] = {"kind": "page", "printed": printed, "pdf_page": idx}
        seen = set()
        for lab, printed in wanted_labels:
            key = norm_label(lab)
            if key in seen:
                continue
            seen.add(key)
            hint = pm.to_pdf(printed) if printed else None
            match = _find_label_match(doc, lab, hint)
            if match is None:
                missing.append(lab)
                continue
            idx, matched_key, is_lenient = match
            canon_lab = label_text(matched_key)
            rel = shot_name(citekey, 0, canon_lab, tag=tag)
            if rel in out:
                if norm_label(lab) != matched_key:
                    als = out[rel].setdefault("aliases", [])
                    if lab not in als:
                        als.append(lab)
                continue
            dst = out_root / rel
            if force or not dst.exists() or dst.stat().st_mtime < stale_before:
                got, how = render_figure(doc, idx, canon_lab, dst)
                if got is not None and is_lenient and "lenient" not in how:
                    how = how + "(lenient)"
            else:
                got, how = dst, "cached(lenient)" if is_lenient else "cached"
            if got is None:
                # 图注找到了但区域拿不准：退回图注所在的整页，宁可大也不裁错
                rel = "{}/pdf{:04d}{}.jpg".format(rel.split("/")[0], idx, "_" + tag if tag else "")
                dst = out_root / rel
                if force or not dst.exists() or dst.stat().st_mtime < stale_before:
                    render_page(doc, idx, dst)
                out.setdefault(rel, {"kind": "page", "pdf_page": idx, "how": "figure-fallback", "labels": []})
                if canon_lab not in out[rel]["labels"]:
                    out[rel]["labels"].append(canon_lab)
                continue
            entry = {"kind": "figure", "label": canon_lab, "pdf_page": idx, "how": how}
            if norm_label(lab) != matched_key:
                entry["aliases"] = [lab]
            out[rel] = entry
        vfile.parent.mkdir(parents=True, exist_ok=True)
        vfile.write_text(SHOT_VERSION)
        out["_map"] = {"how": pm.how, "offset": pm.offset, "n_pages": pm.n_pages}
        out["_missing"] = missing
    return out


# ---------------------------------------------------------------------------
# 句 → 原文出处段落（2026-09-20：用户要的是「每一句都有对应正文位置的截图」，不只是图表）
# ---------------------------------------------------------------------------
# 证据句是中文转述、原文是英文，无法靠文本搜索定位。做法：把 PDF 正文切成行级滑动窗口，
# 用多语种向量（bge-m3）跨语言匹配；句中数字在窗口里出现是强加分；札记标了页码的只在
# 那一页找。够自信才配图——配错出处比不配更糟，它会让人对着错的原文去核。

PASSAGE_DPI = 150
WIN_LINES, WIN_STRIDE = 6, 3
PASSAGE_MIN_SCORE = 0.62   # 余弦 + **本文少见的**数字命中加分 ≥ 这个值才配图
PASSAGE_MIN_RAW = 0.55     # 纯余弦的绝对下限：加分再多也不能把它抬过线
PASSAGE_VETO_RAW = 0.70    # 句子带 ≥3 个小数而窗口命中不到 2 个：多半落在了图注/方法段上，纯余弦要到这里才信
PASSAGE_OFFPAGE_RAW = 0.68 # 札记标了页码却要到 ±1 页之外去找：页码多半没错，换页的门槛要高
PASSAGE_APPX_PENALTY = 0.03  # 附录常把正文的话再说一遍：分数接近时优先正文
# 阈值为什么不往上抬（2026-09-21 对抗审核 A，49 对逐张看图）：纯余弦 0.62–0.66 这一带 11 对准、
# 12 对不准，完全分不开。不准的那些几乎都是**真出处当时够不着**（在附录里、被页码锁在错页），
# 够得着之后真出处的余弦高出一大截（0.78/0.80/0.78）。所以修的是候选池与约束，不是阈值。
# 只认复数：回归表里的参照组单元格就叫「Reference」，放宽成单数会把它当成参考文献标题，后半篇
# 正文一个窗口都切不出来（liang2026 BMJ，p.7–12 全空，句子被配到第 1 页的标题框上——看图才发现）。
_REF_HEAD = re.compile(r"^\s*(References|REFERENCES|Bibliography|BIBLIOGRAPHY|Literature Cited|参考文献)\s*$")
# References 之后不是全文终点：附录里的补充表、消融、完整超参恰恰是证据句最爱引的地方（对抗审核 A：
# 全库 116 份 PDF 在 References 之后还有 ≥8 页，出处在附录的句子要么漏配、要么被配到正文里的相似物）。
_APPX_HEAD = re.compile(
    r"^\s*(Appendix|Appendices|APPENDIX|APPENDICES|Supplementa(?:ry|l)\b|SUPPLEMENTA(?:RY|L)\b|"
    r"Supporting Information|Extended Data|Methods\s*$|METHODS\s*$|附录|补充材料|[A-Z](?:\.\d+)*\.?\s+[A-Z][A-Za-z])")
_YEAR = re.compile(r"\b(?:19|20)\d\d\b")
_NUM = re.compile(r"\d+(?:\.\d+)?")
# 这些分节是 agent 自己的话，原文里没有出处。按**关键词**而不是固定节名匹配：精读里常有
# 「对本论文攻防的意义」「净影响」这类自定义标题（对抗审核 A：startswith 四个固定节名漏掉约 54 对）。
NO_SOURCE_SECTIONS = ("对我研究的联想", "交叉核验记录", "逐节通读要点", "版本差异")
_NO_SOURCE_KEYS = ("联想", "攻防", "净影响", "净意义", "启示", "对我", "对本论文", "对本课题", "交叉核验记录",
                   "逐节通读", "版本差异", "读后", "我的")
# 句首规则只收「肯定没有出处」的：质疑句不在其列——它的事实前提多半就在原文里（审核样本 #18）。
_NO_SOURCE_LEAD = re.compile(r"^\s*(?:\*\*)?(?:【?原文未报告】?|本次精读|此前草稿|脚本草稿|草稿称)")
# 句子里当标签/定位符用的数字不是内容：「Table 2」「式 3」「p.14」「第4页」「§5.7」
_LABEL_NUM = re.compile(r"(?i)(?:tables?|figs?\.?|figures?|eqs?\.?|equations?|sections?|sec\.|appendix|algorithm|box|"
                        r"theorem|lemma|supp\w*|图|表|式|节|附录|算法|定理|引理|§|pp?\.|第)\s*[A-Z]?\.?\d+(?:[.\-–]\d+)*\s*[页节章]?")


def _cjk_len(text: str) -> int:
    """有效长度：一个汉字顶 2.5 个拉丁字符。最小窗口长度是按英文标定的，中文一行只有 25–40 字，
    逐行成块的中文 PDF 此前整行整行被丢（吴博综述 34 页只切出 9 个窗口）。"""
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    return len(text) + int(cjk * 1.5)


def _page_blocks(page):
    """一页的文本块：[{"lines": [(Rect, text, size)], "number": n}]，页眉页脚已去。"""
    import fitz
    h = page.rect.height
    out = []
    for blk in page.get_text("dict").get("blocks", []):
        if blk.get("type") != 0:
            continue
        lines = []
        for ln in blk.get("lines", []):
            spans = ln.get("spans", [])
            txt = "".join(sp.get("text", "") for sp in spans).strip()
            r = fitz.Rect(ln["bbox"])
            if not txt or r.y1 < h * 0.06 or r.y0 > h * 0.945:
                continue
            lines.append((r, txt, max((sp.get("size", 0) for sp in spans), default=0)))
        if lines:
            out.append({"lines": lines, "number": blk.get("number", 0)})
    return out


_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")
_COMMON_EN = frozenset("the of and to in a is that for with we are on as this by be an it from at which or "
                       "not data model missing our results were was has have can may such been".split())


def text_looks_garbled(doc, pages: int = 4) -> bool:
    """文本层是不是坏的（ToUnicode 表缺失/错位，抽出来整篇是移位过的乱码）。

    真库实例：MohanPearlJASA2019MissingDataGraphs.pdf 抽出来是 `Ehftqd 6'"( onqsq"xr` —— 每个字母
    往前移了一位（`Figure 6 portrays`）。这种 PDF 的窗口全是乱码，跨语言向量自然谁也匹配不上
    （实测最高余弦 0.46–0.52，全在阈值下），**已经是失败安全的**；这里只把它从静默变成一行告警，
    顺便省掉给一整篇乱码算向量的开销。
    不做自动纠偏：移位不是均匀的（连字与标点另有映射），猜错会产出自信的错图。换一份 PDF 才是解。
    """
    txt = "".join(doc[i].get_text()[:3000] for i in range(1, min(pages, doc.page_count)))
    words = [w.lower() for w in _LATIN_WORD.findall(txt)]
    if len(words) < 150:                       # 中文论文/图多的论文拉丁词本来就少，不判
        return False
    return sum(1 for w in words if w in _COMMON_EN) / len(words) < 0.05


def _lines_from_words(page, y_tol: float = 3.0, col_gap_ratio: float = 0.12):
    """块结构废了的时候，直接按词的坐标重建行。

    真库实例：kwaf284.pdf（AJE 投稿版）14 页却有 6,990 个文本块、3,569 个词——每个词甚至每个
    字都是一个独立块，`_merge_fragments` 的成对合并够不着，整篇只切出 12 个窗口、被窗口池守卫
    整篇跳过。这里按 y 聚行、按横向大间隙切栏，重建出可用的行。
    """
    import fitz
    words = [w for w in page.get_text("words") if (w[4] or "").strip()]
    if not words:
        return []
    gap = page.rect.width * col_gap_ratio
    rows: Dict[int, List] = {}
    for w in words:
        rows.setdefault(int(round(w[1] / y_tol)), []).append(w)
    frags = []                                  # 同一 y 上被大间隙分开的两段属于不同栏
    for _, ws in sorted(rows.items()):
        ws.sort(key=lambda w: w[0])
        cur = [ws[0]]
        for w in ws[1:]:
            if w[0] - cur[-1][2] > gap:
                frags.append(cur); cur = [w]
            else:
                cur.append(w)
        frags.append(cur)
    out = []
    for fr in frags:
        r = fitz.Rect(fr[0][0], min(w[1] for w in fr), fr[-1][2], max(w[3] for w in fr))
        out.append((r, " ".join(w[4] for w in fr), r.height))
    # 按栏（x 中点分桶）再按 y 排，保证同栏的行在列表里相邻——窗口是按列表顺序切的
    out.sort(key=lambda t: (round(((t[0].x0 + t[0].x1) / 2) / max(gap, 1)), t[0].y0))
    return out


def _merge_fragments(blocks):
    """逐行成块的 PDF（每行一个文本块）把相邻的碎块并回段落。

    只在**至少一方 ≤2 行**时才并，正常分段的 PDF 不受影响；判据是同栏（横向重叠过半）且行距
    不超过 0.7 个行高。不并的话这类 PDF 要么切不出窗口（mathur2026 全篇 12 个窗口），要么截出来
    只有一行字、没法拿来核对内容（对抗审核 A：16 份 PDF 单行窗口占比过半）。
    """
    out = []
    for b in blocks:
        if out:
            a = out[-1]
            ra, rb = a["lines"][-1][0], b["lines"][0][0]
            lh = max(ra.height, 1.0)
            same_col = _x_overlap(ra, rb) >= 0.5 * min(ra.width, rb.width)
            if (len(a["lines"]) <= 2 or len(b["lines"]) <= 2) and same_col and -1 <= rb.y0 - ra.y1 <= 0.7 * lh:
                a["lines"].extend(b["lines"])
                continue
        out.append({"lines": list(b["lines"]), "number": b["number"]})
    return out


def passage_windows(doc, ranges: Optional[Sequence[Tuple[int, int]]] = None) -> List[dict]:
    """正文（含附录）的行级滑动窗口：[{page(1起), rect, text, blk, pos}]。参考文献条目、页眉页脚不要。

    `ranges` 是 PDF 页序的闭区间列表：书籍链路按章（或按已精读章的并集）限定，整本 600 页的书
    只切它真正读过的那几十页——既快，也不会让某一章的句子去匹配另一章的相似段落。
    """
    import fitz
    out: List[dict] = []
    if text_looks_garbled(doc):
        logger.warning("  ⚠️ PDF 文本层是乱码（ToUnicode 表坏了），本篇不做逐句出处定位；换一份 PDF 才是解")
        return out
    out = _windows_from(doc, from_words=False, ranges=ranges)
    # 按**结果**决定要不要回退到按词重建行，而不是按块数这类结构代理指标：块结构看着碎、但
    # `_merge_fragments` 能并回来的 PDF（双栏中文综述）走词路径反而会把左右栏交错在一起。
    # 判据就是后面 locate_passages 用的那条窗口池退化线。
    n_pages = _pages_in(doc, ranges)
    pages = len({w["page"] for w in out}) or len(n_pages)
    if len(out) < 3 * pages and len(n_pages) >= 4:
        alt = _windows_from(doc, from_words=True, ranges=ranges)
        if len(alt) > len(out):
            return alt
    return out


def _pages_in(doc, ranges: Optional[Sequence[Tuple[int, int]]]) -> List[int]:
    """要切窗的 PDF 页序（1 起）。`ranges` 为空 = 整本。"""
    if not ranges:
        return list(range(1, doc.page_count + 1))
    want = set()
    for a, b in ranges:
        want.update(range(max(1, int(a)), min(doc.page_count, int(b)) + 1))
    return sorted(want)


def _windows_from(doc, from_words: bool, ranges: Optional[Sequence[Tuple[int, int]]] = None) -> List[dict]:
    import fitz
    out: List[dict] = []
    in_refs, ref_size, seen_refs = False, 0.0, False
    for pi1 in _pages_in(doc, ranges):
        pi = pi1 - 1
        page = doc[pi]
        blocks = ([{"lines": _lines_from_words(page), "number": 0}] if from_words
                  else _merge_fragments(_page_blocks(page)))
        for blk in blocks:
            lines = []
            for r, txt, size in blk["lines"]:
                if _REF_HEAD.match(txt):
                    in_refs, ref_size, seen_refs = True, size, True
                    lines = []
                    continue
                if in_refs:
                    # 附录标题：够短、字号不小于 References 标题、没有年份和逗号（参考文献条目三样都占）
                    if (_APPX_HEAD.match(txt) and len(txt) <= 70 and size >= ref_size - 0.6
                            and not _YEAR.search(txt) and "," not in txt):
                        in_refs = False
                    else:
                        continue
                lines.append((r, txt))
            if not lines:
                continue
            n = len(lines)
            starts = [0] if n <= WIN_LINES + 2 else list(range(0, n - WIN_LINES + 1, WIN_STRIDE))
            if starts[-1] + WIN_LINES < n and n > WIN_LINES + 2:
                starts.append(n - WIN_LINES)
            for s0 in starts:
                seg = lines if n <= WIN_LINES + 2 else lines[s0:s0 + WIN_LINES]
                text = re.sub(r"(\w)- (\w)", r"\1\2", " ".join(t for _, t in seg))
                if _cjk_len(text) < 60:
                    continue
                rect = fitz.Rect(seg[0][0])
                for r, _ in seg[1:]:
                    rect |= r
                out.append({"page": pi + 1, "rect": tuple(rect), "text": text, "blk": (pi, blk["number"]),
                            "pos": s0, "appx": seen_refs})
    return out


def _nums(text: str) -> set:
    return {x.rstrip("0").rstrip(".") if "." in x else x for x in _NUM.findall(text.replace(",", ""))} - {"1", "2", "3", "0"}


def _content_nums(text: str) -> set:
    """句子里的**内容**数字：先把「Table 2 / 式 3 / p.14 / 第4页」这类标签里的数字拿掉。"""
    return _nums(_LABEL_NUM.sub(" ", text or ""))


def has_no_source(sentence: dict) -> bool:
    sec = sentence.get("section") or ""
    return (any(sec.startswith(k) for k in NO_SOURCE_SECTIONS) or any(k in sec for k in _NO_SOURCE_KEYS)
            or bool(_NO_SOURCE_LEAD.match(sentence.get("text") or "")))


def locate_passages(doc, sentences: List[dict], embed, page_map: Optional[PageMap] = None,
                    windows: Optional[List[dict]] = None, win_vecs=None,
                    ranges: Optional[Sequence[Tuple[int, int]]] = None) -> List[Optional[dict]]:
    """为每句找原文出处。返回与 sentences 等长的列表：{page, rect, score, raw, how} 或 None。

    sentences: [{"text", "page"(札记页码，可无), "section"}]；embed: texts -> (n,d) ndarray。
    score = 原始余弦 raw + 数字命中加分，只用于排序与展示；**过不过线看 raw**（v4，2026-09-21）：
    此前阈值卡在加分之后，「300/500/1000/0.5」这类满篇都是的数字能把余弦 0.64 的图注抬到 0.76。
    """
    import numpy as np
    import fitz
    wins = windows if windows is not None else passage_windows(doc, ranges)
    res: List[Optional[dict]] = [None] * len(sentences)
    todo = [i for i, s in enumerate(sentences) if not has_no_source(s) and (s.get("text") or "").strip()]
    if not wins or not todo:
        return res
    # 窗口池退化（扫描件、每页被拆成上千个零碎文本块）：出处多半不在池里，硬配只会配错
    n_text_pages = len({w["page"] for w in wins})
    if len(wins) < 3 * max(n_text_pages, 1) and len(_pages_in(doc, ranges)) >= 4:
        return res
    W = win_vecs if win_vecs is not None else embed([w["text"] for w in wins])
    Q = embed([sentences[i]["text"] for i in todo])
    W = W / (np.linalg.norm(W, axis=1, keepdims=True) + 1e-9)
    Q = Q / (np.linalg.norm(Q, axis=1, keepdims=True) + 1e-9)
    sim = Q @ W.T
    wnums = [_nums(w["text"]) for w in wins]
    df: Dict[str, int] = {}
    for wn in wnums:
        for x in wn:
            df[x] = df.get(x, 0) + 1
    rare_cap = max(8, len(wins) // 40)             # 滑窗有重叠：同一处数字会落进相邻几个窗口
    wpage = np.array([w["page"] for w in wins])
    appx = np.array([PASSAGE_APPX_PENALTY if w.get("appx") else 0.0 for w in wins])
    picks: Dict[int, Tuple[int, float, float, str, int]] = {}
    for qi, si in enumerate(todo):
        s = sentences[si]
        raw = sim[qi]
        qn = _content_nums(s["text"])
        qdec = {x for x in qn if "." in x}
        rare_hits = np.array([sum(1 for x in (qn & wn) if len(x) >= 2 and df.get(x, 0) <= rare_cap) for wn in wnums])
        # 「300/500/1000/0.5」这类满篇都是的数字此前每个 +0.04，能把余弦 0.64 的图注抬到 0.76
        bonus = np.array([min(0.12, 0.04 * r + 0.01 * (len(qn & wn) - r)) for r, wn in zip(rare_hits, wnums)]) \
            if qn else np.zeros(len(wins))
        rank = raw + bonus - appx
        vetoed = np.array([len(qdec & wn) < 2 for wn in wnums]) if len(qdec) >= 3 else np.zeros(len(wins), bool)
        # 绝对下限：数字加分最多 +0.12，光靠它能把余弦 0.50 的段落抬过 0.62。实测 rossiUnreasonable
        # 那句「图3/图6 沿横轴报告缺失率 0.00、0.10…0.99」被配到 Label Propagation 的超参网格
        # [0.1,0.2,…,0.95,0.99] 上——数字全中、内容无关（raw=0.539）。审核样本里真出处的最低余弦
        # 是 0.571，所以 0.55 这条线不会伤到真出处；全库只影响 53 句（0.3%）。
        accept = np.where(vetoed, raw >= PASSAGE_VETO_RAW,
                          (raw + bonus >= PASSAGE_MIN_SCORE) & (raw >= PASSAGE_MIN_RAW))

        def best(mask, extra=None) -> Optional[int]:
            m = mask & accept if extra is None else mask & accept & extra
            return int(np.argmax(np.where(m, rank, -9.0))) if m.any() else None

        hint = s.get("page")
        if not hint:                               # 句子正文里自带的页码提示：「（§5.7, p.14）」「第4页」
            m = re.search(r"(?<![A-Za-z])pp?\.\s*(\d{1,4}(?:\s*[-–]\s*\d{1,4})?)|第\s*(\d{1,4})\s*页", s.get("text") or "")
            hint = (m.group(1) or m.group(2)) if m else None
        want = [page_map.to_pdf(p) for p in parse_pages(hint)] if page_map else []
        want = [w for w in want if w]
        chosen = None
        if want:
            # 页码是强提示但不是铁律：札记页码差一页、印刷页与 PDF 页错位都常见。此前锁死在那一页，
            # 只能在错页里挑个最像的（审核样本：yan2024 真出处 p.9、提示 8；niu2025 p.4、提示 5）。
            # 同页能过线就留在同页；后一档要**明显**更好（+0.06）才换页，±1 页之外还要余弦够硬。
            on = np.isin(wpage, want)
            near = np.isin(wpage, [p + d for p in want for d in (-1, 0, 1)])
            far_ok = (raw >= PASSAGE_OFFPAGE_RAW) | (rare_hits >= 2)
            for b, how in ((best(on), "page"), (best(near), "page±1"), (best(~near, far_ok), "off-page")):
                if b is not None and (chosen is None or rank[b] > rank[chosen[0]] + 0.06):
                    chosen = (b, how)
        else:
            b = best(np.ones(len(wins), bool))
            if b is not None:
                chosen = (b, "global")
        if chosen is None:
            continue
        b, how = chosen
        picks[si] = (b, float(raw[b]), float(rank[b]), how, int(rare_hits[b]))
    # 多句挤到同一个窗口：多半是一张图注/一段总述把讲表内数字的句子全吸了过去（对抗审核 A：
    # ceriscioli2026 十句 SHD 结果全配到同一张表注上，分数 0.63–0.82）。有少见数字命中的留下，
    # 其余只留余弦最高的两句。
    by_win: Dict[int, List[int]] = {}
    for si, (b, *_rest) in picks.items():
        by_win.setdefault(b, []).append(si)
    for b, sis in by_win.items():
        if len(sis) >= 4:
            weak = sorted((si for si in sis if picks[si][4] < 1), key=lambda si: -picks[si][1])
            for si in weak[2:]:
                picks.pop(si)
    qpos = {si: qi for qi, si in enumerate(todo)}
    for si, (b, raw_b, rank_b, how, _hits) in picks.items():
        rect = fitz.Rect(wins[b]["rect"])
        for nb in (b - 1, b + 1):                  # 出处常跨窗口：相邻窗口也够像就并进来
            if 0 <= nb < len(wins) and wins[nb]["blk"] == wins[b]["blk"] and sim[qpos[si]][nb] >= raw_b - 0.04:
                rect |= fitz.Rect(wins[nb]["rect"])
        res[si] = {"page": wins[b]["page"], "rect": tuple(rect), "score": round(rank_b, 3),
                   "raw": round(raw_b, 3), "how": how}
    return res


def render_passage(doc, pdf_index: int, rect, out: Path, dpi: int = PASSAGE_DPI) -> Path:
    import fitz
    page = doc[pdf_index - 1]
    clip = (fitz.Rect(rect) + (-10, -1.5, 10, 1.5)) & page.rect   # 纵向留白再大就会露出邻行的半行字
    _save(page.get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72), clip=clip, alpha=False), out)
    return out


PASSAGE_VERSION = "5"


_SHOT_SUBDIR = "assets/shots"        # 与 notes._SHOT_DIR / vault.SHOT_DIR 同值


def crop_index(assets_root: Path) -> Dict[Tuple[str, str], str]:
    """(citekey 目录名, 句键) -> 相对 assets_root 的逐句出处图路径。

    给概念页/问答页的证据表用：那两处的证据句就是精读里的句子，图早就渲染好了，按句键查表就能
    挂上链接——不必也不该再渲染一遍。只收磁盘上真在的文件。
    """
    import json
    out: Dict[Tuple[str, str], str] = {}
    root = Path(assets_root)
    if not root.is_dir():
        return out
    for cache in sorted(root.glob("*/passages.*.json")):
        ck = cache.parent.name
        try:
            items = (json.loads(cache.read_text("utf-8")) or {}).get("items") or {}
        except Exception:                                    # noqa: BLE001
            continue
        for key, v in items.items():
            if v and (root / v["rel"]).is_file():
                out.setdefault((ck, key), v["rel"])
    return out


def crop_for(crops: Dict[Tuple[str, str], str], citekey: str, text: str) -> Optional[str]:
    """按 citekey + 句子原文查它的出处图。证据表里的句子做过换行归一化，两种写法都试。"""
    if not (crops and citekey and text):
        return None
    safe = re.sub(r"[^\w.-]+", "_", citekey, flags=re.U)
    for t in (text, text.replace("\n", " ")):
        rel = crops.get((safe, sentence_key(t)))
        if rel:
            return rel
    return None


def sentence_key(text: str) -> str:
    import hashlib
    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:10]


def passages_for_paper(pdf_path: Path, citekey: str, sentences: List[dict], out_root: Path, embed,
                       force: bool = False, page_map: Optional[PageMap] = None,
                       ranges: Optional[Sequence[Tuple[int, int]]] = None) -> Dict[str, dict]:
    """逐句原文出处截图。返回 {句子键: {"rel", "printed", "score"}}（没把握的句子不在其中）。

    结果缓存在 `<citekey>/passages.json`，键 = PDF 指纹 + 算法版本 + 句子内容哈希：finalize 是
    整月重建，不缓存的话每入库一篇新论文，当月所有旧论文都要重新算一遍向量（126 篇的月份
    要十几分钟）。只有**新句子**才触发向量计算；PDF 换了或算法升版则整篇重算。

    `embed=None` 是只读缓存模式：Ollama 没起时 finalize 也要把**已经算过**的出处图写回 md——
    此前那种情况下整步跳过，整月 md 会被重写成一张逐句图都没有的版本（对抗审核 F5）。
    """
    import json
    import fitz
    pdf_path = Path(pdf_path)
    safe = shot_name(citekey, 1).split("/")[0]
    cdir = out_root / safe
    fp, tag = pdf_tag(pdf_path)
    if embed is not None:
        _reap_stale_tags(cdir, tag, pdf_path)
    # 缓存与截图文件名都带 PDF 指纹：同一 citekey 可能对应两份 PDF（同一篇在两个月份桶里各读过
    # 一次）。按 citekey 共用一份缓存时，后重建的月份会因「指纹变了」清空目录，把先重建那个月
    # 的截图删掉——2026-09-20 全量实测 4 篇、209 个坏链。
    cfile = cdir / "passages.{}.json".format(tag)
    cache = {}
    if cfile.exists() and not force:
        try:
            cache = json.loads(cfile.read_text("utf-8"))
        except Exception:
            cache = {}
    # 换 embedding 模型后分数不可比，正负缓存都得作废（此前缓存头不记模型名，换了也照用旧结果）。
    # 只读缓存模式（embed=None）不知道模型，沿用缓存里记的。
    if embed is None:
        # 只读缓存模式绝不作废缓存、绝不删图：向量服务没起时，旧算法算出的图也比整篇没图强，
        # 等服务起来的下一轮再按新版本重算。
        items = cache.get("items") or {}
        return {k: items[k] for k in (sentence_key(x.get("text")) for x in sentences)
                if items.get(k) and (out_root / items[k]["rel"]).is_file()}
    model = str(getattr(getattr(embed, "__self__", None), "model", "") or "")
    stale_q: set = set()
    if cache.get("pdf_fp") != fp or cache.get("v") != PASSAGE_VERSION or cache.get("model", "") != model:
        cache = {"pdf_fp": fp, "v": PASSAGE_VERSION, "model": model, "items": {}, "hints": {}}
        if cdir.is_dir():
            stale_q.update(cdir.glob("q_{}_*.jpg".format(tag)))
    keyed = [(sentence_key(x.get("text")), x) for x in sentences]
    # 页码口径也是缓存键：items 里的 printed 是按当时的 PageMap 换算的，口径一变（页眉推断修正、
    # 书籍改按页标签）旧命中的页码标签就全错，而句子与 PDF 都没变、前面三项键判不出来。
    # 无此字段的旧缓存视为一致并补写——否则一次升级会让全库截图整批重算。
    with fitz.open(str(pdf_path)) as doc:
        pm = page_map or build_page_map(doc, [p for _, x in keyed for p in parse_pages(x.get("page"))])
    sig = "{}:{}:{}".format(pm.how, pm.offset, len(pm.labels or {}))
    if cache.get("pmap", sig) != sig:
        cache = {"pdf_fp": fp, "v": PASSAGE_VERSION, "model": model, "items": {}, "hints": {}}
        if cdir.is_dir():
            stale_q.update(cdir.glob("q_{}_*.jpg".format(tag)))
    cache["pmap"] = sig
    items = cache["items"]
    hints = cache.setdefault("hints", {})
    # 命中过但图不在了（被误删、assets 目录被清过）也算新句：缓存只记「算过」，图才是产物，
    # 不重算的话这一句的出处图永远回不来。负缓存（None）不受影响。
    # 页码锚改了也算新句：句子文字没变、只订正了 page 时，旧的命中（或旧的「没找到」）不该沿用。
    new = [(k, x) for k, x in keyed
           if k not in items or (items[k] and not (out_root / items[k]["rel"]).is_file())
           or hints.get(k, "") != str(x.get("page") or "")]
    written_q: set = set()
    if new:
        with fitz.open(str(pdf_path)) as doc:
            found = locate_passages(doc, [x for _, x in new], embed, pm, ranges=ranges)
            for (k, x), r in zip(new, found):
                hints[k] = str(x.get("page") or "")
                if r is None:
                    items[k] = None
                    continue
                rel = "{}/q_{}_{}.jpg".format(safe, tag, k)
                dst = out_root / rel
                render_passage(doc, r["page"], r["rect"], dst)
                written_q.add(dst.resolve())
                items[k] = {"rel": rel, "printed": pm.to_printed(r["page"]), "score": r["score"],
                            "raw": r.get("raw"), "how": r.get("how")}
        cdir.mkdir(parents=True, exist_ok=True)
        tmp = cfile.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), "utf-8")
        tmp.replace(cfile)
    for old in stale_q:
        if old.is_file() and old.resolve() not in written_q:
            old.unlink()
    return {k: items[k] for k, _ in keyed if items.get(k) and (out_root / items[k]["rel"]).is_file()}
