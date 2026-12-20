"""文档结构缓存、译文续跑和最终失败状态。"""
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import fitz
import pytest

import main
from src.core.exceptions import TranslationError
from src.core.schema import (
    APISettings, ContentSegment, DocumentConfig, FileSettings, LoggingSettings, ProcessingSettings, Settings,
)
from src.parser import loader
from src.translator.support import CachePersistenceManager, CheckpointManager
from src.workflow import workflow


def segment(sid, source, translation=""):
    return ContentSegment(segment_id=sid, original_text=source, translated_text=translation)


@pytest.fixture
def book(tmp_path):
    path = tmp_path / "book.pdf"
    path.write_bytes(b"book")
    settings = SimpleNamespace(
        files=SimpleNamespace(document_path=path, output_base_dir=tmp_path),
        api=SimpleNamespace(translator_provider="gemini", gemini_api_key="test"),
        processing=ProcessingSettings(RATE_LIMIT_DELAY=0),
        document=DocumentConfig(),
    )
    wf = workflow.TranslationWorkflow(settings)
    wf.translator = Mock()
    return wf


@pytest.mark.parametrize("raw", ["[]", "[", "{}", '[{"segment_id":"bad"}]'])
def test_invalid_structure_is_preserved_and_reparsed(book, raw, monkeypatch):
    book.structure_path.write_text(raw)
    parser = Mock()
    parser.return_value.run.return_value = [segment(1, "source")]
    monkeypatch.setattr(loader, "PDFParser", parser)
    book._load_document()
    backup, = book.project_dir.glob("structure_map.json.corrupt-*")
    assert backup.read_text() == raw
    assert book._segment_index == {1: 0}
    book._load_document()
    parser.return_value.run.assert_called_once()
    assert json.loads(book.structure_path.read_text())[0]["original_text"] == "source"


@pytest.mark.parametrize("change", ["range", "margin", "chunk", "toc", "disabled", "invalid_meta"])
def test_reparse_preserves_unambiguous_translations(book, monkeypatch, change):
    parser = Mock()
    parser.return_value.run.side_effect = [
        [segment(0, "A", "甲"), segment(1, "A", "另一译法"), segment(2, "B", "乙"),
         segment(3, "C", "[Failed: timeout]"), segment(4, "D", "丁")],
        [segment(0, "A"), segment(1, "B"), segment(2, "A"), segment(3, "C"),
         segment(4, "changed"), segment(5, "D"), segment(6, "D")],
    ]
    monkeypatch.setattr(loader, "PDFParser", parser)
    book._load_document()
    book._initialize_checkpoint()
    book.checkpoint.get_pending_segments(book.all_segments)
    book.checkpoint.save_checkpoint()
    meta = book.project_dir / "structure_meta.json"
    before = json.loads(meta.read_text())
    assert {"start_page", "end_page", "margin_top", "margin_bottom", "margin_left",
            "margin_right", "use_vision", "max_chunk_size", "custom_toc_path",
            "use_toc_hierarchy", "toc_mode"} <= before.keys()
    if change == "range":
        book.settings.document.page_range = (2, 5)
    elif change == "margin":
        book.settings.document.margin_left = 0.1
    elif change == "chunk":
        book.settings.processing.max_chunk_size += 1
    elif change == "toc":
        book.settings.document.custom_toc_path = book.project_dir / "toc.csv"
    elif change == "disabled":
        book.settings.processing.enable_cache = False
    else:
        meta.write_text("{")
    book._load_document()
    assert [s.translated_text for s in book.all_segments] == ["甲", "乙", "", "", "", "", ""]
    assert json.loads(book.structure_path.read_text()) == [s.model_dump() for s in book.all_segments]
    book._initialize_checkpoint()
    assert book.checkpoint.get_pending_segments(book.all_segments) == book.all_segments[2:]
    book.settings.processing.enable_cache = True
    book._load_document()
    assert parser.call_count == 2


def test_vision_reparse_uses_new_crop_and_page(book):
    with fitz.open() as pdf:
        pdf.new_page(width=144, height=144)
        pdf.new_page(width=144, height=144)
        pdf.save(book.file_path)
    book.settings.processing.use_vision_mode = True
    book.settings.document.page_range = (1, 1)
    wf = workflow.TranslationWorkflow(book.settings)
    wf._load_document()
    first, = wf.all_segments
    assert fitz.Pixmap(first.image_path).width == 400
    first.translated_text = "整页"
    wf._save_structure_map(wf.all_segments)
    wf.settings.document.margin_left = 0.5
    wf._load_document()
    cropped, = wf.all_segments
    assert fitz.Pixmap(cropped.image_path).width == 200
    assert not cropped.is_translated
    cropped.translated_text = "第一页右半"
    wf._save_structure_map(wf.all_segments)
    wf.settings.document.page_range = (2, 2)
    wf._load_document()
    assert wf.all_segments[0].page_index == 1
    assert not wf.all_segments[0].is_translated


def test_empty_pipeline_cannot_replace_structure_or_metadata(book, monkeypatch):
    book._save_structure_map([segment(0, "A", "甲")])
    book._load_document()
    assert book.all_segments[0].translated_text == "甲"
    meta = book.project_dir / "structure_meta.json"
    meta.write_text("{}")
    original = book.structure_path.read_bytes()

    def parser(source, destination, settings):
        def run():
            destination.write_text("[]")
            return []
        return SimpleNamespace(run=run)

    monkeypatch.setattr(loader, "PDFParser", parser)
    with pytest.raises(TranslationError):
        book._load_document()
    assert book.structure_path.read_bytes() == original
    assert meta.read_text() == "{}"
    assert not list(book.project_dir.glob("*.tmp"))


@pytest.mark.parametrize("checkpoint", [None, "{", "{}", '{"completed_segments":null}'])
@pytest.mark.parametrize("reprocess", [True, False])
def test_resume_distinguishes_drafts_and_formal_translations(book, checkpoint, reprocess):
    book.all_segments = [segment(0, "A", "正式甲"), segment(1, "B"), segment(2, "C")]
    book.translator.translate_batch.return_value = ["预译乙"]
    book._pretranslate_batch(book.all_segments[:2])
    book._save_structure_map(book.all_segments)
    if checkpoint is not None:
        (book.project_dir / "checkpoint.json").write_text(checkpoint)
    resumed = workflow.TranslationWorkflow(book.settings)
    resumed.settings.processing.reprocess_pretranslated = reprocess
    resumed.translator = Mock()
    resumed.translator.translate_batch.return_value = ["正式乙", "正式丙"] if reprocess else ["正式丙"]
    resumed._load_document()
    resumed._initialize_checkpoint()
    resumed._run_translation_loop()
    sent = resumed.translator.translate_batch.call_args.args[0]
    assert [s.segment_id for s in sent] == ([1, 2] if reprocess else [2])
    assert resumed.checkpoint.get_completed_segment_ids() == {0, 1, 2}
    assert [s.translated_text for s in resumed.all_segments] == [
        "正式甲", "正式乙" if reprocess else "预译乙", "正式丙",
    ]
    assert all("pretranslated" not in item for item in json.loads(book.structure_path.read_text()))


def test_fast_mode_accepts_pretranslation_with_existing_checkpoint(book):
    book.settings.processing.reprocess_pretranslated = False
    book.all_segments = [segment(0, "A"), segment(1, "B", "已有预译")]
    CheckpointManager(book.settings).save_checkpoint()
    book.translator.translate_batch.return_value = ["甲"]
    book._pretranslate_batch(book.all_segments)
    book._initialize_checkpoint()
    book._run_translation_loop()
    book.translator.translate_batch.assert_called_once()
    assert CheckpointManager(book.settings).get_completed_segment_ids() == {0, 1}


def test_checkpoint_reconciles_failure_and_blank_text(book):
    checkpoint = CheckpointManager(book.settings)
    checkpoint.mark_segment_completed(1)
    checkpoint.mark_segment_failed(1, "timeout")
    assert not checkpoint.is_segment_completed(1)
    checkpoint.get_pending_segments([segment(1, "A")])
    assert checkpoint.checkpoint_data["failed_segments"][0]["segment_id"] == 1
    checkpoint.mark_segment_completed(1)
    assert checkpoint.checkpoint_data["failed_segments"] == []
    blank = segment(1, "A", "   ")
    assert checkpoint.get_pending_segments([blank]) == [blank]
    checkpoint.save_checkpoint()
    assert json.loads(checkpoint.checkpoint_file.read_text())["completed_segments"] == []


@pytest.mark.parametrize("use_async", [True, False])
def test_batch_failure_keeps_previous_text(book, use_async):
    book.all_segments = [segment(i, str(i), "已有译文") for i in range(3)] + [segment(3, "D")]
    book._initialize_checkpoint()
    results = ["[Failed: timeout]", "", "  ", "丁"]
    if use_async:
        book.translator.async_translator.translate_text_batch_async = AsyncMock(return_value=results)
        count = book._run_async_translation(book.all_segments)
    else:
        book.translator.translate_batch.return_value = results
        count = book._run_sync_translation(book.all_segments)
    assert count == 1
    assert [s.translated_text for s in book.all_segments] == ["已有译文"] * 3 + ["丁"]
    assert not book.checkpoint.checkpoint_data["failed_segments"]


def test_disabled_quality_check_refreshes_failures_without_retry(book):
    book.settings.processing.enable_quality_check = False
    book.all_segments = [segment(0, "A", "甲"), segment(1, "B", "[Failed: timeout]"), segment(2, "C", " ")]
    book._run_sync_translation = Mock()
    book._glossary_violations = Mock()
    book._quality_check()
    report = book.project_dir / "quality_report.json"
    assert book.still_failed_count == 2
    assert [s["segment_id"] for s in json.loads(report.read_text())["still_failed_after_retry"]] == [1, 2]
    book.all_segments = book.all_segments[:1]
    book._quality_check()
    assert book.still_failed_count == 0
    assert json.loads(report.read_text())["still_failed_after_retry"] == []
    book._run_sync_translation.assert_not_called()
    book._glossary_violations.assert_not_called()


def test_workflow_reuses_project_directory_and_gemini_manager(book, monkeypatch):
    file_hash = Mock(side_effect=AssertionError("duplicate file read"))
    monkeypatch.setattr("src.utils.file.get_file_hash", file_hash)
    gemini = Mock()
    monkeypatch.setattr(workflow, "GeminiTranslator", gemini)
    book.all_segments = [segment(0, "A")]
    book._initialize_translator()
    book._initialize_checkpoint()
    gemini.assert_called_once_with(
        book.settings,
        cache_manager=book.cache_manager,
        project_id=book.project_name,
        project_dir=book.project_dir,
    )
    assert book.cache_manager.project_dir == book.checkpoint.project_dir == book.project_dir
    assert CachePersistenceManager(book.settings, project_id=book.project_name).project_dir == book.project_dir
    assert CheckpointManager(book.settings, project_dir=book.project_dir).project_dir == book.project_dir
    file_hash.assert_not_called()


def test_gemini_cache_is_model_specific_and_closes_clients(book, monkeypatch):
    manager = CachePersistenceManager(book.settings, project_dir=book.project_dir)
    save = Mock(wraps=manager._save_metadata)
    monkeypatch.setattr(manager, "_save_metadata", save)
    client = Mock()
    client.caches.create.side_effect = [
        SimpleNamespace(name="cache-a"), SimpleNamespace(name="cache-b"), TimeoutError(),
    ]
    monkeypatch.setattr("google.genai.Client", Mock(return_value=client))
    assert manager.get_or_create_system_cache("prompt", "a") == "cache-a"
    assert manager.get_or_create_system_cache("prompt", "b") == "cache-b"
    assert manager.get_or_create_system_cache("prompt", "a") == "cache-a"
    assert manager.get_or_create_system_cache("prompt", "c") is None
    assert not manager._pending_cache_creation
    assert save.call_count == 2
    assert client.close.call_count == 3
    saved = json.loads(manager.cache_metadata_file.read_text())["system_instruction"]
    assert {r["model_name"] for r in saved.values()} == {"a", "b"}


def test_single_book_partial_failure_exits_after_execution(book, monkeypatch):
    config = book.project_dir / "config.env"
    config.write_text("API__TRANSLATOR_PROVIDER=deepseek\nPROCESSING__BATCH_SIZE=1\nLOGGING__LOG_LEVEL=INFO\n")
    monkeypatch.setattr(sys, "argv", ["main.py", str(book.file_path), "--config", str(config), "--mode", "1"])
    monkeypatch.setattr(main, "setup_logging", Mock())
    monkeypatch.setattr(main.os, "isatty", lambda fd: False)
    task = Mock(still_failed_count=2)
    monkeypatch.setattr(main, "TranslationWorkflow", Mock(return_value=task))
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 1
    task.execute.assert_called_once()


def test_reparse_backs_up_unmigrated_translations(book, monkeypatch):
    old = [
        segment(1, "duplicated", "旧译文一"),
        segment(2, "duplicated", "旧译文二"),
    ]
    book.structure_path.write_text(json.dumps([s.model_dump() for s in old], ensure_ascii=False))
    meta_path = book.structure_path.with_name("structure_meta.json")
    meta_path.write_text(json.dumps({"max_chunk_size": 10}))
    parser = Mock()
    parser.return_value.run.return_value = [segment(1, "merged text")]
    monkeypatch.setattr(loader, "PDFParser", parser)
    book._load_document()
    backup, = book.project_dir.glob("structure_map.json.bak-*")
    assert json.loads(backup.read_text(encoding="utf-8"))[0]["translated_text"] == "旧译文一"
    assert json.loads(book.structure_path.read_text(encoding="utf-8"))[0]["original_text"] == "merged text"


@pytest.mark.parametrize("provider, fallback", [
    ("deepseek", ""),
    ("deepseek", "claude-agent"),
    ("gemini", ""),
    ("ollama", ""),
    ("claude-agent", ""),
])
def test_workflow_initialize_translator_reuses_project_id(tmp_path, monkeypatch, provider, fallback):
    doc = tmp_path / "book.pdf"
    doc.touch()
    settings = Settings(
        _env_file=None,
        api=APISettings(
            translator_provider=provider,
            fallback_providers=fallback,
            openai_api_key="test",
            openai_base_url="https://api.deepseek.com",
            gemini_api_key="test",
        ),
        files=FileSettings(document_path=doc, output_base_dir=tmp_path),
        processing=ProcessingSettings(use_vision_mode=True, retain_original=False, enable_gemini_caching=False),
        logging=LoggingSettings(),
    )
    monkeypatch.setattr("src.translator.agent.shutil.which", lambda name: "/tmp/claude")

    with patch("src.workflow.workflow.get_file_hash", return_value="bookhash"):
        wf = workflow.TranslationWorkflow(settings)
    with patch("google.genai.Client"), patch("src.utils.file.get_file_hash") as reread:
        wf._initialize_translator()
        reread.assert_not_called()
    assert wf.translator.doc_hash == "bookhash"
    assert wf.translator.project_dir == wf.project_dir
    wf._cleanup_resources()
