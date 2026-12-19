#!/usr/bin/env python3
"""把导言区中文化，拼接译文块，写入译者注（出处 + 许可），产出可用 xelatex 编译的主文件。

用法:
    python3 -I build_main.py --work <工作目录> --chunks <chunks 目录> --out <build 目录>/main_zh.tex

前提：<工作目录>/meta.json（fetch_arxiv.py 产出）、<chunks>/preamble.en.tex、<chunks>/*.zh.tex。
build 目录应事先由编排者复制好 eprint/ 全部文件，并用译好的 \\input 子文件覆盖同名原件。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

THEOREM_ZH = {
    "Theorem": "定理", "Proposition": "命题", "Lemma": "引理", "Corollary": "推论",
    "Definition": "定义", "Assumption": "假设", "Remark": "注", "Example": "例",
    "Conjecture": "猜想", "Claim": "断言", "Fact": "事实", "Observation": "观察",
    "Condition": "条件", "Notation": "记号", "Problem": "问题", "Hypothesis": "假说",
    "Property": "性质", "Algorithm": "算法",
}
CREF_ZH = r"""
\makeatletter\@ifpackageloaded{cleveref}{%
\crefformat{section}{第~#2#1#3~节}\Crefformat{section}{第~#2#1#3~节}%
\crefformat{subsection}{第~#2#1#3~节}\Crefformat{subsection}{第~#2#1#3~节}%
\crefformat{appendix}{附录~#2#1#3}\Crefformat{appendix}{附录~#2#1#3}%
\crefformat{equation}{式~(#2#1#3)}\Crefformat{equation}{式~(#2#1#3)}%
\crefname{figure}{图}{图}\Crefname{figure}{图}{图}%
\crefname{table}{表}{表}\Crefname{table}{表}{表}%
\crefname{theorem}{定理}{定理}\crefname{lemma}{引理}{引理}%
\crefname{proposition}{命题}{命题}\crefname{corollary}{推论}{推论}%
\crefname{definition}{定义}{定义}\crefname{assumption}{假设}{假设}%
\crefname{remark}{注}{注}\crefname{algorithm}{算法}{算法}%
}{}\makeatother
"""
NAMES_ZH = r"""
\renewcommand{\proofname}{证明}
\renewcommand{\figurename}{图}
\renewcommand{\tablename}{表}
\renewcommand{\appendixname}{附录}
\renewcommand{\abstractname}{摘要}
\providecommand{\algorithmname}{算法}
"""


def localize_preamble(pre: str, times_like: bool) -> str:
    # pdflatex 专用行在 xelatex 下要么报错要么和 fontspec 打架
    pre = re.sub(r"^(\s*\\pdfoutput\s*=\s*1)", r"% \1", pre, flags=re.M)
    pre = re.sub(r"^(\s*\\usepackage\[[^\]]*\]\{(inputenc|fontenc)\})", r"% \1", pre, flags=re.M)
    pre = re.sub(r"^(\s*\\usepackage\{(inputenc|fontenc)\})", r"% \1", pre, flags=re.M)
    # ctex 紧跟 \documentclass
    pre = re.sub(r"(\\documentclass(\[[^\]]*\])?\{[^}]+\}[^\n]*\n)",
                 r"\1\\usepackage[UTF8,scheme=chinese,heading=false,fontset=fandol,linespread=1.15]{ctex}\n",
                 pre, count=1)

    # \newtheorem{env}[shared]{Name}[within] 里的 Name
    def th(m):
        name = m.group(3)
        return m.group(1) + "{" + THEOREM_ZH.get(name, name) + "}"
    pre = re.sub(r"(\\newtheorem\*?\{[^}]+\}(\[[^\]]*\])?)\{([A-Za-z ]+)\}", th, pre)

    tail = (
        NAMES_ZH
        + r"\makeatletter\@ifpackageloaded{caption}{\captionsetup{labelsep=quad}}{}\makeatother"
        + "\n"
        + CREF_ZH
    )
    if times_like:
        tail += r"\setmainfont{TeX Gyre Termes}\setsansfont{TeX Gyre Heros}\setmonofont{TeX Gyre Cursor}" + "\n"
    return pre.rstrip() + "\n\n% ===== translate-paper：中文化 =====\n" + tail + "\n"


_LATEX_ESCAPES = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
_LATEX_ESCAPE_RE = re.compile("|".join(re.escape(k) for k in _LATEX_ESCAPES))


def _latex_escape(text: str) -> str:
    return _LATEX_ESCAPE_RE.sub(lambda m: _LATEX_ESCAPES[m.group(0)], str(text or ""))


def _strip_tex_comments(text: str) -> str:
    return re.sub(r"(?<!\\)%.*", "", text)


def _find_cmd_arg_span(text: str, cmd: str) -> tuple[int, int, int, int] | None:
    """找到首个非注释 \\cmd[...]{...} 的 (cmd_start, arg_start, arg_end, cmd_end)。"""
    pat = re.compile(rf"(?<!\\)\\{cmd}(?![a-zA-Z])\s*(?:\[[^\]]*\]\s*)?\{{")
    for m in pat.finditer(text):
        line_start = text.rfind("\n", 0, m.start()) + 1
        prefix = text[line_start:m.start()]
        if re.search(r"(?<!\\)%", prefix):
            continue
        arg_start = m.end()
        depth = 1
        i = arg_start
        n = len(text)
        while i < n and depth > 0:
            ch = text[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return m.start(), arg_start, i, i + 1
            i += 1
    return None


def _strip_cmd_with_arg(text: str, cmds: tuple[str, ...]) -> str:
    pat = re.compile(rf"(?<!\\)\\(?:{'|'.join(cmds)})(?![a-zA-Z])\s*(?:\[[^\]]*\]\s*)?\{{")
    while True:
        m = pat.search(text)
        if not m:
            return text
        depth = 1
        i = m.end()
        n = len(text)
        while i < n and depth > 0:
            if text[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
            i += 1
        text = text[:m.start()] + " " + text[i:]


def _clean_tex_text(raw: str) -> str:
    s = _strip_tex_comments(raw)
    s = _strip_cmd_with_arg(
        s,
        ("thanks", "footnote", "affil", "affiliation", "email", "inst", "orcidID",
         "textsuperscript", "IEEEauthorrefmark"),
    )
    s = re.sub(r"\\([&%_#$])", r"\1", s)
    s = s.replace(r"\\", " ")
    s = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?", " ", s)
    s = s.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", s).strip()


def _extract_title(tex: str) -> str:
    span = _find_cmd_arg_span(tex, "title")
    if not span:
        return ""
    return _clean_tex_text(tex[span[1]:span[2]])


def _extract_authors(tex: str) -> list[str]:
    span = _find_cmd_arg_span(tex, "author")
    if not span:
        return []
    raw = _strip_tex_comments(tex[span[1]:span[2]])
    raw = _strip_cmd_with_arg(
        raw,
        ("thanks", "footnote", "affil", "affiliation", "email", "inst", "orcidID",
         "textsuperscript", "IEEEauthorrefmark"),
    )
    parts = re.split(r"\\and\b", raw)
    authors: list[str] = []
    for part in parts:
        first_line = part.split(r"\\")[0]
        cleaned = _clean_tex_text(first_line)
        if cleaned:
            authors.append(cleaned)
    if len(authors) == 1 and "," in authors[0]:
        comma_parts = [p.strip() for p in authors[0].split(",") if p.strip()]
        if len(comma_parts) > 1:
            return comma_parts
    return authors


def notice_text(meta: dict, preamble: str = "", body: str = "") -> str:
    authors = list(meta.get("authors") or [])
    if not authors:
        authors = _extract_authors(preamble) or _extract_authors(body)
    first = _latex_escape(authors[0].split(",")[0]) if authors else ""
    who = (first + " 等人") if len(authors) > 1 and first else (first or "原作者")
    title_raw = str(meta.get("title") or "").strip()
    if not title_raw:
        title_raw = _extract_title(preamble) or _extract_title(body)
    title = _latex_escape(title_raw or "原论文")
    arxiv_id = str(meta.get("arxiv_id") or "").strip()
    abs_url = str(meta.get("abs_url") or "").strip()
    src_parts = []
    if arxiv_id:
        src_parts.append("arXiv:" + _latex_escape(arxiv_id))
    if abs_url:
        src_parts.append(r"\url{" + abs_url + "}")
    src_info = ("（" + "，".join(src_parts) + "）") if src_parts else ""
    raw_lic = str(meta.get("license") or "").strip()
    lic = _latex_escape(raw_lic)
    lic_url = str(meta.get("license_url") or "").strip()
    if raw_lic == "not_checked":
        lic_clause = "依据用户提供的文件翻译，未核对许可。"
    elif lic and lic_url:
        lic_clause = "原文按 " + lic + r" 许可发布（\url{" + lic_url + "}），本译文依同一许可提供。"
    elif lic:
        lic_clause = "原文按 " + lic + " 许可提供。"
    else:
        lic_clause = "译文仅用于个人学习与研究。"
    return (
        r"\textbf{译者注：}本文是 " + who + r" 论文 \emph{" + title + "}" + src_info
        + "的中文译本。" + lic_clause
        + "译文未经原作者审阅，公式、表格数据与参考文献保留原文，如有出入以原文为准。"
    )


def insert_notice(body: str, note: str) -> tuple[str, str]:
    span = _find_cmd_arg_span(body, "printAffiliationsAndNotice")
    if span:
        start, arg_start, arg_end, end = span
        orig = body[arg_start:arg_end].strip()
        merged = (orig + " " + note) if orig else note
        return body[:start] + r"\printAffiliationsAndNotice{" + merged + "}" + body[end:], "printAffiliationsAndNotice"
    block = "\n{\\par\\noindent\\footnotesize " + note + "\\par\\medskip}\n"
    m = re.search(r"\\end\{abstract\}", body)
    if m:
        return body[:m.end()] + block + body[m.end():], "after-abstract"
    m = re.search(r"\\maketitle", body)
    if m:
        return body[:m.end()] + block + body[m.end():], "after-maketitle"
    m = re.search(r"\\begin\{document\}", body)
    if m:
        return body[:m.end()] + block + body[m.end():], "after-begin-document"
    return block + body, "prepend"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True)
    ap.add_argument("--chunks", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    work, chunks, out = Path(a.work), Path(a.chunks), Path(a.out)
    meta = json.loads((work / "meta.json").read_text())
    pre = (chunks / "preamble.en.tex").read_text()
    build = out.parent
    styles = "".join(p.read_text(errors="ignore") for p in build.glob("*.sty")) + pre
    times_like = bool(re.search(r"\{(times|mathptmx|newtxtext|ptm)\}", styles))

    parts = sorted(p for p in chunks.glob("[A-Z].zh.tex"))
    missing = [p.name.replace(".en.", ".zh.") for p in chunks.glob("[A-Z].en.tex")
               if not (chunks / p.name.replace(".en.", ".zh.")).exists()]
    if missing:
        raise SystemExit(f"缺译文块：{missing}")

    manifest_path = chunks / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        missing_inputs = list(dict.fromkeys(
            item["file"]
            for item in (manifest.get("inputs") or [])
            if (item.get("chars") or 0) > 0
            and item.get("file")
            and not (work / "zh" / item["file"]).exists()
        ))
        if missing_inputs:
            raise SystemExit(f"缺子文件译文：{missing_inputs}")

    body = "".join(p.read_text() for p in parts)
    body, where = insert_notice(body, notice_text(meta, pre, body))

    out.write_text(localize_preamble(pre, times_like) + body)

    toplevel = str(meta.get("toplevel") or "").strip()
    target_bbl = out.with_suffix(".bbl")
    if toplevel and not any(build.glob("*.bib")) and not target_bbl.exists():
        top_path = Path(toplevel)
        for bbl in (
            build / top_path.with_suffix(".bbl"),
            build / f"{top_path.stem}.bbl",
            work / "eprint" / top_path.with_suffix(".bbl"),
            work / "eprint" / f"{top_path.stem}.bbl",
        ):
            if bbl.is_file():
                shutil.copy2(bbl, target_bbl)
                break

    # 已知样式文件里写死的英文标签（本地副本，可随时加条目）
    patched = []
    for sty in build.glob("*.sty"):
        s = sty.read_text(errors="ignore")
        s2 = s.replace(r"\centerline{\large\bf Abstract}", r"\centerline{\large\bf 摘要}")
        s2 = s2.replace("{ }Correspondence to: ", "{ }通讯作者：")
        if s2 != s:
            sty.write_text(s2)
            patched.append(sty.name)

    print(f"写出 {out}（{len(parts)} 块，译者注位置：{where}，Times 字体替换：{times_like}，"
          f"样式补丁：{patched or '无'}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
