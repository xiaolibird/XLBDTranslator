"""双语 Markdown、PDF 和 EPUB 的正文与原文排版。"""
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from src.core.schema import ContentSegment
from src.renderer.epub import EPUBRenderer
from src.renderer.markdown import MarkdownRenderer
from src.renderer.pdf import PDFRenderer


@pytest.fixture
def segments():
    return [ContentSegment(
        segment_id=1,
        original_text="This is the original text.\nWith multiple lines.",
        translated_text="这是译文。\n包含多行。",
    )]


def test_markdown_rendering(bilingual_settings, segments):
    markdown = MarkdownRenderer(bilingual_settings).render_to_string(segments, title="测试文档")
    assert "\n这是译文。\n包含多行。\n" in markdown
    assert "\n> This is the original text.\n> With multiple lines." in markdown


def test_pdf_blockquote_conversion(bilingual_settings, segments):
    html = PDFRenderer(bilingual_settings)._build_html_body(segments, "Document", "测试文档")
    soup = BeautifulSoup(html, "html.parser")
    assert "这是译文。" in soup.select_one(".content-block p").get_text()
    original = soup.select_one("hr.bilingual-separator + span.original")
    assert original.get_text(" ", strip=True) == "This is the original text. With multiple lines."


def test_epub_bilingual_rendering(bilingual_settings):
    html, count = EPUBRenderer(bilingual_settings)._replace_text_in_html(
        b"<html><body><p>This is the original paragraph.</p></body></html>",
        {"This is the original paragraph.": "这是翻译后的段落。"},
    )
    assert count == 1
    soup = BeautifulSoup(html.decode("utf-8"), "html.parser")
    assert soup.select_one("p > span.translated").get_text() == "这是翻译后的段落。"
    original = soup.select_one("span.translated + br + span.original")
    assert original.get_text() == "This is the original paragraph."
    assert "color: #999" in original["style"]


def test_css_styles():
    css_path = Path(__file__).resolve().parents[1] / "config" / "pdf_style.css"
    css = css_path.read_text(encoding="utf-8")
    assert ".content-block {" in css
    assert ".bilingual-separator {" in css
    assert ".translated {" in css
    original = css.split(".original {", 1)[1].split("}", 1)[0]
    assert "color: #969696" in original
    assert "LXGW-WenKai-Pure" in original
