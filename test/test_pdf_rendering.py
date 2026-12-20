"""WeasyPrint 对多语文本、Markdown 和项目样式表的渲染。"""
from pathlib import Path

import markdown2
import pytest

try:
    weasyprint = pytest.importorskip("weasyprint")
except OSError as exc:
    pytest.skip(f"WeasyPrint 系统库不可用: {exc}", allow_module_level=True)


@pytest.mark.parametrize("text", [
    "这是测试文本",
    "！？。，、；：\"\"''《》【】（）",
    "——…€£¥§©®™",
    "繁體中文測試",
    "English + 中文 + 123",
])
def test_font_embedding(text):
    pdf = weasyprint.HTML(string=f"<p>{text}</p>").write_pdf()
    assert pdf.startswith(b"%PDF-")


def test_long_text_rendering():
    long_text = "这是一段很长的文本。" * 100
    html = f"<blockquote><p>{long_text}</p></blockquote>"
    assert weasyprint.HTML(string=html).write_pdf().startswith(b"%PDF-")


def test_markdown_html_conversion():
    markdown_text = """
## 📚 测试章节

这是正文内容，包含**粗体**和*斜体*。

> 这是引用块
> 包含多行

- 列表项 1
- 列表项 2

###### --- 原文第 1 页 ---
"""
    html = markdown2.markdown(
        markdown_text, extras=["fenced-code-blocks", "tables", "header-ids", "code-friendly"]
    )
    assert "<strong>粗体</strong>" in html and "<em>斜体</em>" in html
    assert "<blockquote>" in html and "<li>列表项 1</li>" in html
    assert weasyprint.HTML(string=html).write_pdf().startswith(b"%PDF-")


def test_css_rendering(tmp_path):
    css_path = Path(__file__).resolve().parents[1] / "config" / "pdf_style.css"
    html = """<html lang="zh-CN"><body>
        <h2>📚 测试标题</h2>
        <div class="content-block">
            <p>这是测试引用块的内容。</p>
            <hr class="bilingual-separator">
            <span class="original">Original text.</span>
        </div>
    </body></html>"""
    output = tmp_path / "test_css_rendering.pdf"
    weasyprint.HTML(string=html).write_pdf(output, stylesheets=[weasyprint.CSS(filename=css_path)])
    assert output.is_file()
    assert output.read_bytes().startswith(b"%PDF-")
