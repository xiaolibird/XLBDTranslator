"""翻译批次、断点续跑、渲染与批量命令的行为测试。"""
import asyncio
import json
import signal
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from bs4 import BeautifulSoup

from scripts import translate_books
from src.core.exceptions import APIError
from src.core.schema import ContentSegment, ProcessingSettings
from src.renderer.epub import EPUBRenderer
from src.translator import engine_gemini
from src.translator.engine_gemini_async import AsyncGeminiTranslator
from src.translator.engine_openai import OpenAICompatibleTranslator
from src.workflow import workflow


def _segments(count):
    return [ContentSegment(segment_id=i, original_text=f"source{i}") for i in range(count)]


def _workflow(tmp_path):
    book = tmp_path / "book.epub"
    book.write_bytes(b"book")
    settings = SimpleNamespace(
        files=SimpleNamespace(document_path=book, output_base_dir=tmp_path),
        processing=ProcessingSettings(BATCH_SIZE=1, GLOSSARY_PREAMBLE_RATIO=1, async_max_workers=1),
    )
    wf = workflow.TranslationWorkflow(settings)
    wf.all_segments = _segments(4)
    wf.translator = Mock()
    wf.translator.extract_glossary.side_effect = lambda batch: {
        seg.original_text: seg.translated_text for seg in batch
    }
    return wf


def test_epub_paragraph_counts_keep_following_leaves_aligned():
    renderer = EPUBRenderer(SimpleNamespace(processing=ProcessingSettings()))
    renderer.logger = Mock()
    segments = [
        ContentSegment(segment_id=1, original_text="A\n\nB\n\nC", translated_text="甲\n\n乙"),
        ContentSegment(segment_id=2, original_text="D\n\nE", translated_text="丙\n\n丁\n\n戊"),
        ContentSegment(segment_id=3, original_text="F\n\nG", translated_text="己\n\n庚"),
        ContentSegment(segment_id=4, original_text="H", translated_text="辛\n\n壬"),
    ]
    mapping = renderer._build_translation_map(segments)
    html = "<div>" + "".join(f"<p>{letter}</p>" for letter in "ABCDEFGH") + "</div>"
    rendered, count = renderer._replace_text_in_html(html.encode(), mapping)
    leaves = BeautifulSoup(rendered.decode(), "html.parser").find_all("p")
    assert [p.get_text() for p in leaves] == [
        "甲\n\n乙", "", "", "丙\n\n丁\n\n戊", "", "己", "庚", "辛\n\n壬",
    ]
    assert count == 8
    renderer.logger.warning.assert_called_once()
    assert "3 个片段" in renderer.logger.warning.call_args.args[0]


def test_epub_real_translation_overrides_clear_marker_for_repeated_short_leaf():
    renderer = EPUBRenderer(SimpleNamespace(processing=ProcessingSettings()))
    renderer.logger = Mock()
    segments = [
        ContentSegment(segment_id=1, original_text="Intro\n\nMiddle\n\nYes.", translated_text="开场合并"),
        ContentSegment(segment_id=2, original_text="Yes.\n\nNext", translated_text="好。\n\n下一句"),
    ]
    mapping = renderer._build_translation_map(segments)
    assert mapping["Yes."] == "好。"
    html = "<div><p>Yes.</p><p>Next</p></div>"
    rendered, _ = renderer._replace_text_in_html(html.encode(), mapping)
    leaves = BeautifulSoup(rendered.decode(), "html.parser").find_all("p")
    assert [p.get_text() for p in leaves] == ["好。", "下一句"]


def test_epub_mismatched_segment_skips_clearing_when_head_key_already_taken():
    renderer = EPUBRenderer(SimpleNamespace(processing=ProcessingSettings()))
    renderer.logger = Mock()
    segments = [
        ContentSegment(segment_id=1, original_text="Hello", translated_text="你好"),
        ContentSegment(segment_id=2, original_text="Hello\n\nTail", translated_text="合并译文"),
    ]
    mapping = renderer._build_translation_map(segments)
    assert mapping["Hello"] == "你好"
    assert "Tail" not in mapping


@pytest.mark.parametrize("middle", [ConnectionError("offline"), ["[Failed: missing]"]])
def test_async_consecutive_errors_stop_outbound_batches(tmp_path, middle):
    wf = _workflow(tmp_path)
    wf.checkpoint = Mock()
    wf.settings.processing.checkpoint_interval = 10
    send = AsyncMock(side_effect=[TimeoutError(), middle, TimeoutError("offline"), ["译"]])
    wf.translator.async_translator.translate_text_batch_async = send

    with pytest.raises(TimeoutError, match="offline"):
        wf._run_async_translation(wf.all_segments)
    assert send.await_count == 3
    assert wf.checkpoint.mark_segment_failed.call_count == 4
    wf.checkpoint.save_checkpoint.assert_called_once()
    assert sum("熔断" in seg.translated_text for seg in wf.all_segments) == 1


def test_async_success_resets_error_streak(tmp_path):
    wf = _workflow(tmp_path)
    wf.checkpoint = Mock()
    wf.translator.async_translator.translate_text_batch_async = AsyncMock(
        side_effect=[TimeoutError(), ConnectionError(), ["译"], TimeoutError()]
    )
    assert wf._run_async_translation(wf.all_segments) == 1


@pytest.mark.parametrize("progressive", [True, False])
def test_pretranslation_isolates_transient_batch_and_publishes_terms(tmp_path, progressive):
    wf = _workflow(tmp_path)
    wf.settings.processing.enable_progressive_glossary = progressive
    wf.translator.translate_batch.side_effect = [["甲"], TimeoutError("offline"), ["丙"], ["丁"]]
    wf._generate_glossary()

    assert [seg.translated_text for seg in wf.all_segments] == ["甲", "[Failed: offline]", "丙", "丁"]
    assert json.loads((wf.project_dir / "glossary.json").read_text()) == {
        "source0": "甲", "source2": "丙", "source3": "丁",
    }
    assert not (wf.project_dir / "glossary.partial.json").exists()


@pytest.mark.parametrize("progressive", [True, False])
def test_hard_pretranslation_error_preserves_published_glossary(tmp_path, progressive):
    wf = _workflow(tmp_path)
    wf.settings.processing.enable_progressive_glossary = progressive
    wf.settings.processing.skip_pretranslate_if_glossary_exists = False
    final = wf.project_dir / "glossary.json"
    final.write_text('{"previous": "旧"}')
    wf.translator.translate_batch.side_effect = [["甲"], APIError("401 Unauthorized")]
    with pytest.raises(APIError, match="401"):
        wf._generate_glossary()
    assert wf.translator.translate_batch.call_count == 2
    assert json.loads(final.read_text()) == {"previous": "旧"}
    if progressive:
        assert json.loads((wf.project_dir / "glossary.partial.json").read_text()) == {"source0": "甲"}


def test_progressive_resume_reuses_translations_and_publishes_at_limit(tmp_path):
    wf = _workflow(tmp_path)
    wf.translator.translate_batch.side_effect = [["甲"], KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        wf._generate_glossary()
    assert not (wf.project_dir / "glossary.json").exists()

    resumed = _workflow(tmp_path)
    resumed._load_document()
    resumed.settings.processing.glossary_max_terms = 2
    resumed.translator.translate_batch.return_value = ["乙"]
    resumed._generate_glossary()
    resumed.translator.translate_batch.assert_called_once()
    assert json.loads((resumed.project_dir / "glossary.json").read_text()) == {
        "source0": "甲", "source1": "乙",
    }
    assert not (resumed.project_dir / "glossary.partial.json").exists()


@pytest.mark.parametrize("sig", [None, signal.SIGINT, signal.SIGTERM])
def test_execute_owns_handlers_and_releases_resources(tmp_path, sig):
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    wf = _workflow(tmp_path)
    assert workflow._current_workflow is None
    assert all(signal.getsignal(s) == handler for s, handler in previous.items())
    wf._emergency_save = Mock()

    def render():
        assert workflow._current_workflow is wf
        assert all(signal.getsignal(s) is workflow._emergency_save_handler for s in previous)
        if sig:
            workflow._emergency_save_handler(sig, None)

    for step in ("_optimize_batch_size_for_provider", "_initialize_translator", "_load_document",
                 "_generate_glossary", "_initialize_checkpoint", "_run_translation_loop",
                 "_quality_check", "_post_translate_titles"):
        setattr(wf, step, Mock())
    wf._render_output = render
    if sig:
        with pytest.raises(KeyboardInterrupt if sig == signal.SIGINT else SystemExit):
            wf.execute()
        wf._emergency_save.assert_called_once()
    else:
        wf.execute()
    wf.translator.cleanup.assert_called_once()
    assert workflow._current_workflow is None
    assert all(signal.getsignal(s) == handler for s, handler in previous.items())


def _openai(*contents):
    client = OpenAICompatibleTranslator.__new__(OpenAICompatibleTranslator)
    client.settings = SimpleNamespace(processing=ProcessingSettings(MAX_RETRIES=2))
    client.is_local = client.is_deepseek = client.use_long_text_mode = False
    client.api_key = client.model = "test"
    client.base_url = "https://example.com"
    client.prompt_manager = Mock()
    client.prompt_manager.format_text_prompt.return_value = "text"
    client._build_system_instruction = Mock(return_value="system")
    client._http_post_json = Mock(side_effect=[
        json.dumps({"choices": [{"message": {"content": value}}]}) for value in contents
    ])
    return client


@pytest.mark.parametrize("empty", [None, "", " \n\t "])
def test_openai_empty_content_retries(monkeypatch, empty):
    client = _openai(empty, '{"translations":[{"id":0,"translation":"译"}]}')
    monkeypatch.setattr(client._translate_text_batch.retry, "wait", lambda state: 0)
    assert client._translate_text_batch(_segments(1), "") == ["译"]
    assert client._http_post_json.call_count == 2


def test_openai_nonempty_truncated_content_keeps_recoverable_translation():
    client = _openai('[{"id":0,"translation":"译文')
    assert client._translate_text_batch(_segments(1), "") == ["译文[...翻译被截断]"]
    client._http_post_json.assert_called_once()


@pytest.mark.parametrize("http_options", [True, False])
def test_gemini_client_timeout_in_milliseconds(monkeypatch, http_options):
    client = Mock()
    monkeypatch.setattr(engine_gemini.genai, "Client", client)
    if not http_options:
        monkeypatch.delattr(engine_gemini.types, "HttpOptions", raising=False)
    base = engine_gemini.GeminiTranslator.__new__(engine_gemini.GeminiTranslator)
    base.settings = SimpleNamespace(
        api=SimpleNamespace(gemini_api_key="test"), processing=ProcessingSettings(REQUEST_TIMEOUT=17)
    )
    base._configure_api()
    if http_options:
        assert client.call_args.kwargs["http_options"].timeout == 17000
    else:
        client.assert_called_once_with(api_key="test")


def test_gemini_async_delegates_text_and_propagates_errors():
    segments = _segments(1)
    glossary = {"source": "译"}

    def translate(batch, context, terms):
        assert threading.current_thread() is not threading.main_thread()
        assert (batch, context, terms) == (segments, "context", glossary)
        return ["译"]

    base = SimpleNamespace(settings=SimpleNamespace(processing=ProcessingSettings()),
                           _translate_text_batch=Mock(side_effect=translate))
    with AsyncGeminiTranslator(base) as translator:
        assert asyncio.run(translator.translate_text_batch_async(segments, "context", glossary)) == ["译"]
        base._translate_text_batch.side_effect = APIError("402 Payment Required")
        with pytest.raises(APIError, match="402"):
            asyncio.run(translator.translate_text_batch_async(segments, ""))
        assert base._translate_text_batch.call_count == 2


def test_directory_skips_finished_books_but_explicit_paths_are_allowed(tmp_path):
    folder = tmp_path / "nested"
    folder.mkdir()
    book = folder / "Book.EPUB"
    finished = folder / "Book_Translated.epub"
    mobile = folder / "Book_Translated_mobile.pdf"
    for path in (book, finished, mobile):
        path.touch()
    assert translate_books.collect_books([str(tmp_path), str(book)]) == [book.resolve()]
    assert translate_books.collect_books([str(finished), str(mobile)]) == [finished.resolve(), mobile.resolve()]


@pytest.mark.parametrize("remaining, exit_code", [(0, 0), (3, 1)])
def test_batch_summary_reports_remaining_segments_and_runs_next_book(
    tmp_path, monkeypatch, capsys, remaining, exit_code
):
    for name in ("a.pdf", "b.epub"):
        (tmp_path / name).touch()
    monkeypatch.setattr(sys, "argv", ["translate_books.py", str(tmp_path)])
    monkeypatch.setattr(translate_books, "build_settings", Mock())
    monkeypatch.setattr(translate_books, "setup_logging", Mock())
    first, second = Mock(still_failed_count=remaining), Mock(still_failed_count=0)
    monkeypatch.setattr(translate_books, "TranslationWorkflow", Mock(side_effect=[first, second]))

    assert translate_books.main() == exit_code
    first.execute.assert_called_once()
    second.execute.assert_called_once()
    summary = capsys.readouterr().out.split("批量翻译汇总")[-1]
    assert "✅ b.epub" in summary
    if remaining:
        assert "⚠️ a.pdf" in summary and "3 段翻译失败" in summary
        assert "完成 1/2 本" in summary
    else:
        assert "完成 2/2 本" in summary
