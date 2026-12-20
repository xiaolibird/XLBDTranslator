"""双语 Markdown 文件和 HTML 转 EPUB 的内容回读。"""
import markdown2
import pytest
from bs4 import BeautifulSoup
from ebooklib import ITEM_DOCUMENT, epub

from src.core.schema import ContentSegment
from src.renderer import MarkdownRenderer
from src.renderer.epub import render_html_to_epub


@pytest.fixture
def segments():
    return [
        ContentSegment(
            segment_id=1,
            original_text="This is a test paragraph.",
            translated_text="这是一个测试段落。",
            page_index=0,
            is_new_chapter=True,
            chapter_title="Chapter 1: Introduction",
            toc_level=2
        ),
        ContentSegment(
            segment_id=2,
            original_text="Another paragraph with more content.\nIt has multiple lines.",
            translated_text="另一个包含更多内容的段落。\n它有多行。",
            page_index=0,
            is_new_chapter=False
        ),
        ContentSegment(
            segment_id=3,
            original_text="Final paragraph on a new page.",
            translated_text="新页面上的最后一段。",
            page_index=1,
            is_new_chapter=False
        )
    ]


def test_pure_markdown_output(tmp_path, bilingual_settings, segments):
    output = tmp_path / "test_pure_markdown.md"
    MarkdownRenderer(bilingual_settings).render_to_file(
        segments, output, title="Test Document", translated_title="测试文档"
    )
    content = output.read_text(encoding="utf-8")
    assert "# 测试文档 - Test Document" in content
    assert "这是一个测试段落。" in content
    assert "> It has multiple lines." in content
    assert "新页面上的最后一段。" in content
    assert "<span" not in content and "<hr" not in content


def test_html_to_epub(tmp_path, bilingual_settings, segments):
    markdown = MarkdownRenderer(bilingual_settings).render_to_string(
        segments, title="Test Document", translated_title="测试文档"
    )
    body = markdown2.markdown(markdown, extras=["fenced-code-blocks", "tables", "header-ids"])
    output = tmp_path / "test_document.epub"
    render_html_to_epub(
        html_content=f'<html lang="zh-CN"><body>{body}</body></html>',
        output_path=output,
        settings=bilingual_settings,
        title="Test Document",
        translated_title="测试文档",
    )

    book = epub.read_epub(str(output))
    text = "\n".join(
        BeautifulSoup(item.get_body_content(), "html.parser").get_text()
        for item in book.get_items_of_type(ITEM_DOCUMENT)
    )
    assert "这是一个测试段落。" in text
    assert "It has multiple lines." in text
    assert "新页面上的最后一段。" in text
