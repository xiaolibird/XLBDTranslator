"""书稿解析、段落回填与页码绑定。"""
from pathlib import Path
from unittest.mock import Mock

import fitz
import pytest
from bs4 import BeautifulSoup
from ebooklib import epub

from src.core.exceptions import TranslationError
from src.core.schema import ContentSegment
from src.parser.formats import EPUBParser, PDFParser
from src.parser.helpers import parse_epub_toc, process_unified_toc
from src.renderer.epub import EPUBRenderer
from src.renderer.markdown import MarkdownRenderer
from src.renderer.pdf import PDFRenderer


def test_pdf_range_inherits_chapter_and_keeps_pages_separate(tmp_path, bilingual_settings):
    path = tmp_path / "book.pdf"
    with fitz.open() as doc:
        for text in ("title", "intro", "first", "second", "next"):
            doc.new_page().insert_text((50, 50), text)
        doc.set_toc([[1, "Book", 1], [2, "Chapter", 2], [1, "End", 5]])
        doc.save(path)

    bilingual_settings.document.page_range = (3, 5)
    bilingual_settings.processing.use_breadcrumb = False
    cache = tmp_path / "structure.json"
    cache.write_text("saved")
    segments = PDFParser(path, cache, bilingual_settings).run()
    assert cache.read_text() == "saved"
    assert [(s.original_text, s.page_index, s.chapter_title, s.toc_level, s.is_new_chapter)
            for s in segments] == [
        ("first", 2, "Chapter", 2, True),
        ("second", 3, "Chapter", 2, False),
        ("next", 4, "End", 1, True),
    ]


def test_pdf_auto_vision_skips_blank_pages_and_respects_text_mode(tmp_path, bilingual_settings):
    path = tmp_path / "scan.pdf"
    with fitz.open() as doc:
        text_page = doc.new_page(width=120, height=120)
        text_page.insert_text((10, 40), "readable")
        scan = text_page.get_pixmap().tobytes()
        image_page = doc.new_page(width=120, height=120)
        image_page.insert_image(image_page.rect, stream=scan)
        logo_page = doc.new_page(width=120, height=120)
        logo_page.insert_image(fitz.Rect(0, 0, 20, 20), stream=scan)
        doc.new_page()
        doc.save(path)

    cache = tmp_path / "structure.json"
    bilingual_settings.processing.use_vision_mode = None
    bilingual_settings.document.margin_top = 0.2
    segments = PDFParser(path, cache, bilingual_settings).run()
    assert [(s.page_index, s.content_type) for s in segments] == [(0, "text"), (1, "image")]
    assert Path(segments[1].image_path).is_file()
    assert not cache.exists()

    bilingual_settings.processing.use_vision_mode = False
    bilingual_settings.document.page_range = (2, 4)
    with pytest.raises(TranslationError):
        PDFParser(path, cache, bilingual_settings).run()
    assert not cache.exists()


def test_rotated_text_and_image_use_display_margins(tmp_path, bilingual_settings):
    parser = PDFParser(tmp_path / "book.pdf", tmp_path / "structure.json", bilingual_settings)
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=200)
        page.insert_text((20, 70), "top")
        page.insert_text((310, 70), "bottom")
        page.set_rotation(90)
        assert parser._extract_text(page, 0).split() == ["top", "bottom"]
        full = parser._save_page_image(page, 0)
        bilingual_settings.document.margin_top = 0.5
        assert parser._extract_text(page, 0) == "bottom"
        cropped = parser._save_page_image(page, 0)
        assert fitz.Pixmap(cropped).height < fitz.Pixmap(full).height
        bilingual_settings.document.margin_top = 0.0
        bilingual_settings.document.margin_bottom = 0.5
        assert parser._extract_text(page, 0) == "top"
        assert parser._save_page_image(page, 0) != cropped


def _parse_epub(tmp_path, settings, html):
    book = epub.EpubBook()
    book.set_identifier("book")
    book.set_title("Book")
    book.set_language("en")
    chapter = epub.EpubHtml(title="Chapter", file_name="chapter.xhtml", content=html)
    book.add_item(chapter)
    book.add_item(epub.EpubNcx())
    book.toc = [chapter]
    book.spine = [chapter]
    path = tmp_path / "book.epub"
    epub.write_epub(str(path), book)
    return EPUBParser(path, tmp_path / "structure.json", settings).run()


def test_epub_chunk_limit_includes_blank_lines_and_reassembles_long_leaf(tmp_path, bilingual_settings):
    bilingual_settings.processing.max_chunk_size = 10
    bilingual_settings.processing.retain_original = False
    html = "<body><p>aaaa</p><p>bbbb</p><p>ccccc</p><p>First. Second. Third.</p><p>end</p></body>"
    segments = _parse_epub(tmp_path, bilingual_settings, html)
    assert [s.original_text for s in segments] == [
        "aaaa\n\nbbbb", "ccccc", "First.", "Second.", "Third.", "end",
    ]
    assert [s.is_new_chapter for s in segments] == [True, False, False, False, False, False]
    for segment in segments:
        segment.translated_text = segment.original_text.upper()
    renderer = EPUBRenderer(bilingual_settings)
    result, count = renderer._replace_text_in_html(html.encode(), renderer._build_translation_map(segments))
    assert count == 5
    assert [p.get_text() for p in BeautifulSoup(result, "html.parser").find_all("p")] == [
        "AAAA", "BBBB", "CCCCC", "FIRST. SECOND. THIRD.", "END",
    ]


def test_epub_repeated_chunks_follow_source_positions(tmp_path, bilingual_settings):
    bilingual_settings.processing.max_chunk_size = 4
    bilingual_settings.processing.retain_original = False
    html = "<body><p>abcdabcdxyz</p><p>end</p></body>"
    segments = _parse_epub(tmp_path, bilingual_settings, html)
    for segment, target in zip(segments, ["甲", "乙", "丙", "末"], strict=True):
        segment.translated_text = target
    renderer = EPUBRenderer(bilingual_settings)
    result, _ = renderer._replace_text_in_html(html.encode(), renderer._build_translation_map(segments))
    assert [p.text for p in BeautifulSoup(result.decode(), "html.parser").find_all("p")] == ["甲乙丙", "末"]


def test_epub_mixed_content_keeps_text_images_and_cells_in_order(tmp_path, bilingual_settings):
    html = ('<body><div>before<p>left<img src="image.png" alt="sun"/>right</p>after'
            '<table><tr><th>head</th><td>cell <b>one</b></td></tr></table></div></body>')
    bilingual_settings.processing.retain_original = False
    segments = _parse_epub(tmp_path, bilingual_settings, html)
    assert len(segments) == 1
    assert segments[0].original_text.split("\n\n") == [
        "before", "left", "[插图: sun]", "right", "after", "head", "cell one",
    ]
    segments[0].translated_text = segments[0].original_text.upper()
    renderer = EPUBRenderer(bilingual_settings)
    result, _ = renderer._replace_text_in_html(html.encode(), renderer._build_translation_map(segments))
    soup = BeautifulSoup(result.decode(), "html.parser")
    assert list(soup.stripped_strings) == ["BEFORE", "LEFT", "RIGHT", "AFTER", "HEAD", "CELL ONE"]
    assert soup.img["src"] == "image.png"
    assert soup.td.get_text() == "CELL ONE"


def test_epub_toc_keeps_unlinked_parent_and_siblings():
    raw = parse_epub_toc([(epub.Section("Part"), [
        epub.Link("a%20b.xhtml#id", "A", "a"), epub.Link("b.xhtml", "B", "b"),
    ])])
    chapters = process_unified_toc(raw)
    assert list(chapters) == ["a b.xhtml", "b.xhtml"]
    assert [c["title"] for c in chapters.values()] == ["Part > A", "Part > B"]
    assert process_unified_toc(raw, use_breadcrumb=False)["b.xhtml"] == {"title": "B", "level": 2}


def test_markdown_keeps_separator_and_literal_backslashes(bilingual_settings):
    bilingual_settings.processing.render_page_markers = False
    bilingual_settings.processing.retain_original = False
    formula = r"\nu \neq \nabla \newcommand \n"
    segments = [ContentSegment(segment_id=i, translated_text=t)
                for i, t in enumerate([formula, "two"])]
    markdown = MarkdownRenderer(bilingual_settings).render_to_string(segments)
    assert formula + "\n\n---\n\ntwo\n\n---\n\n" in markdown


def test_markdown_image_chapter_page_and_multiline_caption(bilingual_settings):
    renderer = MarkdownRenderer(bilingual_settings)
    segment = ContentSegment(segment_id=1, content_type="image", image_path="page.jpg",
                             page_index=7, translated_text="one\n\ntwo\nthree",
                             chapter_title="Chapter", toc_level=2, is_new_chapter=True)
    markdown = renderer.render_segment(segment)
    assert "### 📖 Chapter" in markdown
    assert "> one\n> \n> two\n> three" in markdown
    assert markdown.endswith("---\n\n")
    segment.is_new_chapter = False
    assert "###### --- 原文第 8 页 ---" in renderer.render_segment(segment)


def test_pdf_bilingual_quote_preserves_all_children(bilingual_settings):
    html = '<blockquote><h3>heading</h3><p>text</p><ul><li>item</li></ul></blockquote>'
    soup = BeautifulSoup(PDFRenderer(bilingual_settings)._convert_blockquote_to_original(html), "html.parser")
    original = soup.select_one(".bilingual-separator + .original")
    assert [child.name for child in original.find_all(recursive=False)] == ["h3", "p", "ul"]
    assert original.li.get_text() == "item"


def test_pdf_bilingual_lists_keep_original_outside_translation(bilingual_settings):
    segment = ContentSegment(segment_id=0, original_text="- A\n- B", translated_text="- 甲\n- 乙")
    html = PDFRenderer(bilingual_settings)._build_html_body([segment], "Book", "")
    soup = BeautifulSoup(html, "html.parser")
    assert [li.text for li in soup.select(".content-block > ul > li")] == ["甲", "乙"]
    assert [li.text for li in soup.select(".original li")] == ["A", "B"]


def test_pdf_metadata_tracks_list_heading_and_internal_rule(bilingual_settings):
    bilingual_settings.processing.retain_original = False
    segments = [
        ContentSegment(segment_id=9, page_index=1, translated_text="- a\n- b", chapter_title="List"),
        ContentSegment(segment_id=10, page_index=2),
        ContentSegment(segment_id=11, page_index=3, translated_text="## Head", chapter_title="Head"),
        ContentSegment(segment_id=12, page_index=6, translated_text="first\n\n---\n\nlast", chapter_title="A & B"),
    ]
    html = PDFRenderer(bilingual_settings)._build_html_body(segments, "Book", "")
    blocks = BeautifulSoup(html, "html.parser").select(".content-block")
    assert [block.select_one(".page-marker").text for block in blocks] == ["P2", "P4", "P7"]
    assert [block.select_one(".chapter-title").text for block in blocks] == ["List", "Head", "A & B"]
    assert blocks[0].li.text == "a"
    assert blocks[1].h2.text == "Head"
    assert [p.text for p in blocks[2].find_all("p")] == ["first", "last"]


def test_pdf_from_epub_omits_page_markers(tmp_path, bilingual_settings):
    bilingual_settings.files.document_path = tmp_path / "book.EPUB"
    bilingual_settings.processing.render_page_markers = True
    segments = [ContentSegment(segment_id=5, original_text="one", translated_text="一")]
    html = PDFRenderer(bilingual_settings)._build_html_body(segments, "Book", "")
    assert "content-block" in html
    assert "page-marker" not in html


def test_missing_mobile_css_skips_output(tmp_path, bilingual_settings, monkeypatch):
    renderer = PDFRenderer(bilingual_settings)
    renderer.logger = Mock()
    monkeypatch.setattr(renderer, "_locate_css_file", lambda version: None)
    path = tmp_path / "mobile.pdf"
    assert renderer.render_to_file([], path, version="mobile") == []
    assert not path.exists()
    assert "pdf_style_mobile.css" in renderer.logger.warning.call_args.args[0]


def test_epub_inline_markdown_preserves_trailing_text(bilingual_settings):
    renderer = EPUBRenderer(bilingual_settings)
    sample = "调用 `foo()` 函数以获得 **结果** 和 [文档](https://example.com) 结尾。"

    soup = BeautifulSoup("<p>source</p>", "html.parser")
    renderer._replace_tag_content(soup.p, sample)
    assert soup.p.get_text() == "调用 foo() 函数以获得 结果 和 文档 结尾。"
    assert soup.p.code.text == "foo()"

    soup = BeautifulSoup("<p>source</p>", "html.parser")
    renderer._replace_tag_content_bilingual(soup.p, sample, "Call `foo()` now.", soup)
    assert soup.select_one(".translated").get_text() == "调用 foo() 函数以获得 结果 和 文档 结尾。"
    assert soup.select_one(".original").get_text() == "Call foo() now."


def test_epub_image_alt_strips_illustration_wrapper(bilingual_settings):
    renderer = EPUBRenderer(bilingual_settings)
    html = b'<html><body><img src="sun.png" alt="sun"/></body></html>'
    translation_map = renderer._build_translation_map([
        ContentSegment(segment_id=1, original_text="[插图: sun]", translated_text="[插图: 太阳]"),
    ])
    updated, count = renderer._replace_text_in_html(html, translation_map)
    assert count == 1
    assert BeautifulSoup(updated, "html.parser").img["alt"] == "太阳"


def test_pdf_style_overrides_original_paragraph_typography():
    css = (Path(__file__).resolve().parents[1] / "config" / "pdf_style.css").read_text(encoding="utf-8")
    assert ".content-block .original p" in css
    block = css.split(".content-block .original p", 1)[1].split("}", 1)[0]
    assert "font-size: 10pt !important" in block
    assert "line-height: 1.8 !important" in block
