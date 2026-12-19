# -*- coding: utf-8 -*-
"""Regression tests for translate-paper scripts and skill docs."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "docs" / "skills" / "translate-paper" / "scripts"
DOCS_SKILLS = REPO_ROOT / "docs" / "skills"
ENV_PYTHON = "/Users/xiaolibird/miniconda3/envs/env002_reader/bin/python3.12"


def _load_script(name: str):
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"ws_d_{name}", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. compile.sh
# ---------------------------------------------------------------------------


def _make_fake_tex_bin(bin_dir: Path, log_file: Path, *, write_bibdata: bool = True) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    xelatex = bin_dir / "xelatex"
    bib_line = r'\bibdata{refs}' if write_bibdata else ''
    xelatex.write_text(
        f"""#!/bin/sh
echo "xelatex:$*" >> "{log_file}"
stem=""
for arg in "$@"; do
    case "$arg" in
        *.tex) stem="${{arg%.tex}}" ;;
    esac
done
[ -n "$stem" ] || exit 1
echo "fake log" > "$stem.log"
echo "fake pdf" > "$stem.pdf"
printf '%s\\n' '{bib_line}' > "$stem.aux"
exit 0
""",
        encoding="utf-8",
    )
    xelatex.chmod(xelatex.stat().st_mode | stat.S_IEXEC)

    bibtex = bin_dir / "bibtex"
    bibtex.write_text(
        f"""#!/bin/sh
echo "bibtex:$*" >> "{log_file}"
echo "bibtex ran"
exit 0
""",
        encoding="utf-8",
    )
    bibtex.chmod(bibtex.stat().st_mode | stat.S_IEXEC)


@pytest.mark.parametrize(
    "bad_main",
    ["main;id", "../evil", "$(id)", "a b", "a`id`", "sub/main", "main&echo"],
)
def test_compile_sh_rejects_invalid_main(tmp_path: Path, bad_main: str):
    build = tmp_path / "build"
    build.mkdir()
    log_file = tmp_path / "calls.log"
    bin_dir = tmp_path / "bin"
    _make_fake_tex_bin(bin_dir, log_file)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ.get('PATH', '')}")

    proc = subprocess.run(
        ["bash", str(SCRIPTS_DIR / "compile.sh"), str(build), bad_main],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 2
    assert not log_file.exists()


def test_compile_sh_uses_no_shell_escape_and_skips_bibtex_when_bbl_without_bib(tmp_path: Path):
    build = tmp_path / "build"
    build.mkdir()
    (build / "main_zh.tex").write_text(r"\documentclass{article}\begin{document}x\end{document}")
    (build / "main_zh.bbl").write_text(r"\begin{thebibliography}{1}\end{thebibliography}")

    log_file = tmp_path / "calls.log"
    bin_dir = tmp_path / "bin"
    _make_fake_tex_bin(bin_dir, log_file, write_bibdata=True)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ.get('PATH', '')}")

    proc = subprocess.run(
        ["bash", str(SCRIPTS_DIR / "compile.sh"), str(build), "main_zh"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = log_file.read_text(encoding="utf-8").splitlines()
    xelatex_calls = [c for c in calls if c.startswith("xelatex:")]
    bibtex_calls = [c for c in calls if c.startswith("bibtex:")]
    assert len(xelatex_calls) == 3
    assert all("-no-shell-escape" in c for c in xelatex_calls)
    assert bibtex_calls == []


def test_compile_sh_runs_bibtex_when_bib_present_or_bbl_missing(tmp_path: Path):
    # Case A: .bib present alongside .bbl -> bibtex runs
    build_a = tmp_path / "build_a"
    build_a.mkdir()
    (build_a / "paper_v1.tex").write_text("x")
    (build_a / "paper_v1.bbl").write_text("old")
    (build_a / "refs.bib").write_text("@article{a,title={A}}")

    log_a = tmp_path / "calls_a.log"
    bin_a = tmp_path / "bin_a"
    _make_fake_tex_bin(bin_a, log_a, write_bibdata=True)
    env_a = dict(os.environ, PATH=f"{bin_a}:{os.environ.get('PATH', '')}")

    proc_a = subprocess.run(
        ["bash", str(SCRIPTS_DIR / "compile.sh"), str(build_a), "paper_v1"],
        capture_output=True,
        text=True,
        env=env_a,
        timeout=15,
    )
    assert proc_a.returncode == 0
    assert any(c == "bibtex:paper_v1" for c in log_a.read_text().splitlines())

    # Case B: no .bib and no .bbl -> bibtex runs
    build_b = tmp_path / "build_b"
    build_b.mkdir()
    (build_b / "main_zh.tex").write_text("x")

    log_b = tmp_path / "calls_b.log"
    bin_b = tmp_path / "bin_b"
    _make_fake_tex_bin(bin_b, log_b, write_bibdata=True)
    env_b = dict(os.environ, PATH=f"{bin_b}:{os.environ.get('PATH', '')}")

    proc_b = subprocess.run(
        ["bash", str(SCRIPTS_DIR / "compile.sh"), str(build_b), "main_zh"],
        capture_output=True,
        text=True,
        env=env_b,
        timeout=15,
    )
    assert proc_b.returncode == 0
    assert any(c == "bibtex:main_zh" for c in log_b.read_text().splitlines())


def test_compile_sh_does_not_interpolate_main_into_run():
    src = (SCRIPTS_DIR / "compile.sh").read_text(encoding="utf-8")
    assert "${RUN//MAIN/$MAIN}" not in src
    assert 'sh -c "$RUN" _ "$MAIN"' in src
    assert '-c "$RUN" _ "$MAIN"' in src


# ---------------------------------------------------------------------------
# 2. fetch_arxiv.py
# ---------------------------------------------------------------------------


def test_fetch_arxiv_future_annotations_and_meta_unescape():
    src = (SCRIPTS_DIR / "fetch_arxiv.py").read_text(encoding="utf-8")
    assert "from __future__ import annotations" in src

    mod = _load_script("fetch_arxiv")
    page = '<meta name="citation_title" content="Causal &amp; Missing &#39;Data&#39; &quot;Bounds&quot;" />'
    assert mod.meta_tags(page, "citation_title") == ['Causal & Missing \'Data\' "Bounds"']


def test_fetch_arxiv_classify_scoped_to_abs_license():
    mod = _load_script("fetch_arxiv")

    # CC BY link only in abstract/comments must be blocked
    abstract_only = (
        '<blockquote class="abstract">Code released under '
        'https://creativecommons.org/licenses/by/4.0/.</blockquote>'
    )
    _, _, verdict = mod.classify(abstract_only)
    assert verdict == "block"

    # CC BY in abstract + arXiv nonexclusive in abs-license -> block as arXiv
    mixed = (
        '<blockquote class="abstract">https://creativecommons.org/licenses/by/4.0/</blockquote>'
        '<div class="abs-license"><a href="http://arxiv.org/licenses/nonexclusive-distrib/1.0/">arXiv</a></div>'
    )
    lic, _, verdict = mod.classify(mixed)
    assert verdict == "block"
    assert "nonexclusive-distrib" in lic

    # CC BY inside abs-license -> allow
    allowed = '<div class="abs-license"><a href="https://creativecommons.org/licenses/by-sa/4.0/">CC</a></div>'
    lic, url, verdict = mod.classify(allowed)
    assert verdict == "allow"
    assert lic == "CC BY-SA 4.0"
    assert url == "https://creativecommons.org/licenses/by-sa/4.0/"


def test_fetch_arxiv_extract_uses_filter_data_on_py312(tmp_path: Path):
    mod = _load_script("fetch_arxiv")
    buf = io.BytesIO()
    payload = b"\\documentclass{article}\n\\begin{document}Hi\\end{document}\n"
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("main.tex")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))

    seen_kwargs: list[dict] = []
    orig_extractall = tarfile.TarFile.extractall

    def spy_extractall(self, path=".", members=None, *, numeric_owner=False, filter=None):
        seen_kwargs.append({"filter": filter})
        return orig_extractall(self, path, members=members, numeric_owner=numeric_owner, filter=filter)

    with patch.object(tarfile.TarFile, "extractall", spy_extractall):
        files = mod.extract(buf.getvalue(), tmp_path / "eprint")

    assert files == ["main.tex"]
    assert (tmp_path / "eprint" / "main.tex").read_bytes() == payload
    if sys.version_info >= (3, 12):
        assert seen_kwargs == [{"filter": "data"}]


def test_fetch_arxiv_find_toplevel_validates_readme_path(tmp_path: Path):
    mod = _load_script("fetch_arxiv")

    # Outside file that an attacker tries to point to via 00README.json
    outside = tmp_path / "secret.tex"
    outside.write_text(r"\documentclass{article}\begin{document}secret\end{document}")

    dest = tmp_path / "eprint"
    dest.mkdir()
    real = dest / "real_main.tex"
    real.write_text(r"\documentclass{article}\begin{document}ok\end{document}")

    # Traversal path -> rejected, falls back to real_main.tex
    (dest / "00README.json").write_text(
        json.dumps({"sources": [{"usage": "toplevel", "filename": "../secret.tex"}]})
    )
    assert mod.find_toplevel(dest) == "real_main.tex"

    # Non-existent file -> rejected, falls back to real_main.tex
    (dest / "00README.json").write_text(
        json.dumps({"sources": [{"usage": "toplevel", "filename": "missing.tex"}]})
    )
    assert mod.find_toplevel(dest) == "real_main.tex"

    # Valid nested toplevel inside dest -> accepted
    sub = dest / "src"
    sub.mkdir()
    nested = sub / "entry.tex"
    nested.write_text(r"\documentclass{article}\begin{document}nested\end{document}")
    (dest / "00README.json").write_text(
        json.dumps({"sources": [{"usage": "toplevel", "filename": "src/entry.tex"}]})
    )
    assert mod.find_toplevel(dest) == "src/entry.tex"


# ---------------------------------------------------------------------------
# 3. build_main.py
# ---------------------------------------------------------------------------


def test_build_main_localize_preamble_and_notice_and_insert():
    src = (SCRIPTS_DIR / "build_main.py").read_text(encoding="utf-8")
    assert "from __future__ import annotations" in src

    mod = _load_script("build_main")

    # caption conditional wrap
    out_pre = mod.localize_preamble("\\documentclass{article}\n\\usepackage{amsmath}\n", times_like=False)
    assert r"\makeatletter\@ifpackageloaded{caption}{\captionsetup{labelsep=quad}}{}\makeatother" in out_pre
    assert r"\AtBeginDocument{\captionsetup{labelsep=quad}}" not in out_pre

    # license == "not_checked" + fallback title/author extraction from preamble/body
    meta = {"arxiv_id": "2501.00001", "license": "not_checked", "license_url": ""}
    pre = r"""
\documentclass{article}
\title[Short]{Causal \textbf{Discovery} \& Estimation}
\author{Alice Smith\thanks{MIT} \and Bob Jones\\Stanford}
"""
    note = mod.notice_text(meta, preamble=pre, body="")
    assert "依据用户提供的文件翻译，未核对许可。" in note
    assert "not\\_checked" not in note
    assert "Alice Smith 等人" in note
    assert r"Causal Discovery \& Estimation" in note

    # insert_notice preserves \icmlEqualContribution
    body = r"\begin{document}\printAffiliationsAndNotice{\icmlEqualContribution}\section{Intro}\end{document}"
    out_body, where = mod.insert_notice(body, r"\textbf{译者注：}测试。")
    assert where == "printAffiliationsAndNotice"
    assert r"\printAffiliationsAndNotice{\icmlEqualContribution \textbf{译者注：}测试。}" in out_body

    # empty \printAffiliationsAndNotice{} still works cleanly
    body_empty = r"\begin{document}\printAffiliationsAndNotice{}\end{document}"
    out_empty, _ = mod.insert_notice(body_empty, r"\textbf{译者注：}测试。")
    assert r"\printAffiliationsAndNotice{\textbf{译者注：}测试。}" in out_empty


def test_build_main_manifest_inputs_check_and_bbl_copy(tmp_path: Path):
    mod = _load_script("build_main")

    work = tmp_path / "work"
    chunks = work / "chunks"
    build = work / "build"
    chunks.mkdir(parents=True)
    build.mkdir(parents=True)

    (work / "meta.json").write_text(
        json.dumps({"arxiv_id": "2501.00001", "license": "not_checked", "toplevel": "paper.tex"})
    )
    (chunks / "preamble.en.tex").write_text("\\documentclass{article}\n\\title{Test Paper}\n\\author{Jane Doe}\n")
    (chunks / "A.en.tex").write_text("\\begin{document}\n\\maketitle\nHello.\n\\end{document}\n")
    (chunks / "A.zh.tex").write_text("\\begin{document}\n\\maketitle\n你好。\n\\end{document}\n")
    (chunks / "manifest.json").write_text(
        json.dumps({
            "inputs": [
                {"file": "sections/exp.tex", "chars": 120},
                {"file": "empty.tex", "chars": 0},
                {"file": "missing_orig.tex", "chars": None},
            ]
        })
    )
    (build / "paper.bbl").write_text(r"\begin{thebibliography}{1}\end{thebibliography}")

    # Missing work/zh/sections/exp.tex must fail with SystemExit
    with patch.object(
        sys,
        "argv",
        ["build_main.py", "--work", str(work), "--chunks", str(chunks), "--out", str(build / "main_zh.tex")],
    ):
        with pytest.raises(SystemExit) as exc:
            mod.main()
        assert "sections/exp.tex" in str(exc.value)

    # Once work/zh/sections/exp.tex exists, build succeeds and copies paper.bbl -> main_zh.bbl
    zh_sub = work / "zh" / "sections" / "exp.tex"
    zh_sub.parent.mkdir(parents=True)
    zh_sub.write_text("实验章节。")

    with patch.object(
        sys,
        "argv",
        ["build_main.py", "--work", str(work), "--chunks", str(chunks), "--out", str(build / "main_zh.tex")],
    ):
        assert mod.main() == 0

    assert (build / "main_zh.bbl").read_text() == (build / "paper.bbl").read_text()
    main_tex = (build / "main_zh.tex").read_text()
    assert "Jane Doe" in main_tex
    assert "Test Paper" in main_tex
    assert "依据用户提供的文件翻译，未核对许可。" in main_tex

    # When a .bib file exists in build, paper.bbl must NOT be copied to main_zh.bbl
    (build / "main_zh.bbl").unlink()
    (build / "refs.bib").write_text("@article{k,title={T}}")
    with patch.object(
        sys,
        "argv",
        ["build_main.py", "--work", str(work), "--chunks", str(chunks), "--out", str(build / "main_zh.tex")],
    ):
        assert mod.main() == 0
    assert not (build / "main_zh.bbl").exists()


# ---------------------------------------------------------------------------
# 4. verify_chunk.py
# ---------------------------------------------------------------------------


def test_verify_chunk_struct_commands_paragraphs_and_prose_ratio(tmp_path: Path):
    src = (SCRIPTS_DIR / "verify_chunk.py").read_text(encoding="utf-8")
    assert "from __future__ import annotations" in src

    mod = _load_script("verify_chunk")

    # 1) Valid chunk passes (including optional * and [...], comments on own line)
    en_ok = tmp_path / "ok.en.tex"
    zh_ok = tmp_path / "ok.zh.tex"
    en_ok.write_text(
        "\\section*[Short]{Introduction}\n"
        "% original comment line\n"
        "We study missing data mechanisms in electronic health records.\n\n"
        "\\subsection{Setup}\n"
        "\\paragraph*{Note.} A footnote\\footnote[1]{Detail.} and list:\n"
        "\\begin{itemize}\n\\item[a] First item.\n\\end{itemize}\n"
        "\\caption[Cap]{Figure caption.}\n",
        encoding="utf-8",
    )
    zh_ok.write_text(
        "\\section*[短标题]{引言}\n"
        "我们研究电子健康记录中的缺失数据机制。\n\n"
        "\\subsection{设定}\n"
        "\\paragraph*{注。} 脚注\\footnote[1]{细节。}与列表：\n"
        "\\begin{itemize}\n\\item[a] 第一项。\n\\end{itemize}\n"
        "\\caption[短注]{图注。}\n",
        encoding="utf-8",
    )
    assert mod.check(en_ok, zh_ok) == []

    # 2) Missing \item and \footnote and changed paragraph count are caught
    zh_bad_struct = tmp_path / "bad_struct.zh.tex"
    zh_bad_struct.write_text(
        "\\section*[短标题]{引言}\n"
        "我们研究电子健康记录中的缺失数据机制。\n"
        "\\subsection{设定}\n"
        "\\paragraph*{注。} 列表：\n"
        "\\begin{itemize}\n\\end{itemize}\n"
        "\\caption[短注]{图注。}\n",
        encoding="utf-8",
    )
    probs = mod.check(en_ok, zh_bad_struct)
    joined = "\n".join(probs)
    assert "\\footnote" in joined
    assert "\\item" in joined
    assert "空行分段数" in joined

    # 3) Untranslated prose (>= 30 English words, low CJK ratio) is caught
    en_prose = tmp_path / "prose.en.tex"
    zh_untranslated = tmp_path / "prose.zh.tex"
    en_text = (
        "In this section we rigorously analyze the identifiability conditions of missing not at random "
        "mechanisms across multi-center clinical cohorts and demonstrate how auxiliary variables recover "
        "unbiased treatment effect estimates under mild structural assumptions in longitudinal electronic health records."
    )
    en_prose.write_text(en_text, encoding="utf-8")
    zh_untranslated.write_text("简略摘要。", encoding="utf-8")
    probs_ratio = mod.check(en_prose, zh_untranslated)
    assert any("正文长度比" in p for p in probs_ratio)

    # 4) Pure formula + tabular chunk is NOT falsely flagged by prose ratio
    en_tbl = tmp_path / "tbl.en.tex"
    zh_tbl = tmp_path / "tbl.zh.tex"
    tbl_body = (
        "\\begin{align}\n"
        "\\mathcal{L}(\\theta) = \\sum_{i=1}^n (y_i - f_\\theta(x_i))^2\n"
        "\\end{align}\n\n"
        "\\begin{table}\n"
        "\\caption{Benchmark.}\n"
        "\\begin{tabular}{lll}\n"
        + "\n".join(f"ModelName{i} & DatasetAlpha{i} & MetricScore{i} \\\\" for i in range(20))
        + "\n\\end{tabular}\n\\end{table}\n"
    )
    en_tbl.write_text(tbl_body, encoding="utf-8")
    zh_tbl.write_text(tbl_body.replace("\\caption{Benchmark.}", "\\caption{基准结果。}"), encoding="utf-8")
    assert mod.check(en_tbl, zh_tbl) == []


# ---------------------------------------------------------------------------
# 5. SKILL.md docs contracts
# ---------------------------------------------------------------------------


def test_skill_docs_contracts():
    tp = (DOCS_SKILLS / "translate-paper" / "SKILL.md").read_text(encoding="utf-8")
    assert "$W/zh/<file>" in tp
    assert "cp -R $W/zh/. $W/build/" in tp
    assert f"{ENV_PYTHON} -I" in tp
    assert "find $W/zh" in tp
    assert "cp -R $W/zh/." in tp
    assert ".bbl" in tp
    assert "caption" in tp

    bare_py = re.compile(r"(^|[^/a-zA-Z0-9_-])python(3(\.12)?)?([ \t]|$)", re.M)
    for skill in ("translate-paper", "read-book", "read-paper", "scholar-notes", "translate-book"):
        text = (DOCS_SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
        # Ignore markdown fenced code block headers like ```python
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```python")]
        offending = [ln for ln in lines if bare_py.search(ln)]
        assert offending == [], f"Bare python invocation in {skill}/SKILL.md: {offending}"

    for skill in ("scholar-write", "manuscript-selfcheck"):
        text = (DOCS_SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
        assert "scripts/manage_library.py check-cites" in text
        assert "manage_library.py health" in text

    for skill in ("scholar-notes", "scholar-write"):
        text = (DOCS_SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
        assert "--evidence-only" in text


def test_split_chunks_ignores_commented_input(tmp_path):
    import json
    import subprocess
    import sys

    sec = tmp_path / "sections"
    sec.mkdir()
    (sec / "dead.tex").write_text("old commented content\n", encoding="utf-8")
    (sec / "live.tex").write_text("live content\n", encoding="utf-8")
    main_tex = tmp_path / "main.tex"
    main_tex.write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        "% \\input{sections/dead}\n"
        "\\input{sections/live}\n"
        "\\end{document}\n",
        encoding="utf-8",
    )
    chunks_dir = tmp_path / "chunks"
    res = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS_DIR / "split_chunks.py"), str(main_tex), str(chunks_dir)],
        capture_output=True, text=True, check=True,
    )
    assert res.returncode == 0
    manifest = json.loads((chunks_dir / "manifest.json").read_text(encoding="utf-8"))
    files = [item["file"] for item in manifest["inputs"]]
    assert files == ["sections/live.tex"]
