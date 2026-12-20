"""翻译回退、响应校验与配置入口的离线测试。"""
import json
import subprocess
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError

from src.core.exceptions import APIError, ErrorSeverity, MissingConfigError
from src.core.schema import (APISettings, FileSettings, LoggingSettings,
                             ProcessingSettings, Settings)
from src.translator.agent import ClaudeAgentTranslator
from src.translator.engine import _normalize_translation_list
from src.translator.engine_gemini import GeminiTranslator
from src.translator.engine_openai import OpenAICompatibleTranslator
from src.translator.fallback import FallbackTranslator, classify_fatal
from src.utils.ui import get_user_strategy
from src.workflow.builder import SettingsBuilder


@pytest.fixture
def settings(tmp_path):
    doc = tmp_path / "book.pdf"
    doc.touch()
    return Settings(
        _env_file=None,
        api=APISettings(openai_api_key="test", openai_base_url="https://api.deepseek.com"),
        files=FileSettings(document_path=doc, output_base_dir=tmp_path),
        processing=ProcessingSettings(use_vision_mode=True, retain_original=False),
        logging=LoggingSettings(),
    )


@pytest.fixture
def agent(settings, monkeypatch):
    monkeypatch.setattr("src.translator.agent.shutil.which", lambda name: "/tmp/claude")
    return ClaudeAgentTranslator(settings)


@pytest.mark.parametrize("returncode", [0, 1])
def test_cli_error_keeps_status_before_message(agent, returncode):
    envelope = {"is_error": True, "api_error_status": 429, "result": "See billing details"}
    proc = subprocess.CompletedProcess([], returncode, stdout=json.dumps(envelope))
    with patch("src.translator.agent.subprocess.run", return_value=proc), pytest.raises(APIError) as exc:
        agent._run_cli("translate")
    assert exc.value.status_code == 429
    assert classify_fatal(exc.value) == "soft"


@pytest.mark.parametrize("message, expected", [
    ("You've hit your session limit", "soft"),
    ("OpenAI-compatible HTTPError: 429 See billing details", "soft"),
    ("HTTP 503: authentication service unavailable", "soft"),
    ("502 bad gateway: billing details", "soft"),
    ("HTTPError: 401 usage limit", "hard"),
    ("HTTP 402 quota exceeded", "hard"),
    ("API Error: 403 rate limit", "hard"),
])
def test_provider_error_priority(message, expected):
    assert classify_fatal(APIError(message)) == expected


def test_structured_status_overrides_text():
    assert classify_fatal(APIError("HTTP 429", status_code=403)) == "hard"
    assert classify_fatal(APIError("billing", context={"status_code": 502})) == "soft"
    error = Exception("API unavailable")
    error.code = 503
    assert classify_fatal(error) == "soft"


@pytest.mark.parametrize("value", [None, False, 12, [], {}, "", "  \n"])
def test_invalid_translations_are_marked_per_segment(value, agent):
    rows = [{"id": 1, "translation": value}, {"id": 2, "translation": "译文"}]
    for response in (rows, {"translations": rows}, {"1": value, "2": "译文"}):
        first, second = _normalize_translation_list(response)
        assert first["translation"].startswith("[Failed:")
        assert second["translation"] == "译文"

    with patch.object(agent, "_run_cli", return_value=json.dumps({"translation": value})):
        assert agent._call_vision_api("page.png", "").startswith("[Failed:")


def test_fallback_shares_document_id_and_releases_resources(settings, monkeypatch):
    monkeypatch.setattr("src.translator.agent.shutil.which", lambda name: "/tmp/claude")
    with patch("src.utils.file.get_file_hash", return_value="book") as read:
        with pytest.raises(RuntimeError, match="cancelled"):
            with FallbackTranslator(settings, ["deepseek", "claude-agent"]) as chain:
                pool = chain.async_translator
                idx, first = chain._get_current()
                first.cleanup = Mock()
                chain._mark_failed(idx, "hard", APIError("401"))
                _, second = chain._get_current()
                second.cleanup = Mock()
                assert first.doc_hash == second.doc_hash == "book"
                raise RuntimeError("cancelled")
        read.assert_called_once_with(settings.files.document_path)
    assert pool.executor is None
    first.cleanup.assert_called_once_with()
    second.cleanup.assert_called_once_with()


def test_fallback_closes_gemini_client(settings):
    settings.api.gemini_api_key = "test"
    settings.processing.enable_gemini_caching = False
    with patch("google.genai.Client") as client:
        with FallbackTranslator(settings, ["gemini"]):
            client.return_value.close.assert_not_called()
        client.return_value.close.assert_called_once_with()


@pytest.mark.parametrize("argument", ["project_id", "project_dir"])
def test_precomputed_project_skips_read(settings, tmp_path, argument):
    value = "known" if argument == "project_id" else tmp_path / "known"
    with patch("src.utils.file.get_file_hash") as read:
        with FallbackTranslator(settings, ["deepseek"], **{argument: value}) as chain:
            assert chain.doc_hash == chain._get_current()[1].doc_hash == "known"
        read.assert_not_called()


@pytest.mark.parametrize("suffix, enabled", [(".EPUB", False), (".pdf", True)])
def test_preset_page_markers_follow_document_type(settings, tmp_path, suffix, enabled):
    doc = tmp_path / ("other" + suffix)
    doc.touch()
    built = SettingsBuilder(settings).document_path(doc).use_preset("balanced").build()
    assert built.processing.render_page_markers is enabled


def test_cache_switch_controls_global_cache(settings):
    disabled = SettingsBuilder(settings).enable_cache(False).build()
    assert not disabled.processing.enable_cache
    assert not disabled.processing.enable_gemini_caching
    enabled = SettingsBuilder(settings).use_preset("debug").enable_cache().build()
    assert enabled.processing.enable_cache
    assert not enabled.processing.enable_gemini_caching


@pytest.mark.parametrize("field", ["checkpoint_interval", "max_chunk_size", "async_max_workers"])
@pytest.mark.parametrize("value", [0, -1])
def test_processing_limits_must_be_positive(settings, field, value):
    with pytest.raises(ValidationError, match=field):
        ProcessingSettings(**{field: value})
    with pytest.raises(ValueError, match=field):
        SettingsBuilder(settings).custom(field, value).build()


def test_python_field_names_and_aliases(tmp_path):
    assert APISettings(translator_provider="deepseek").translator_provider == "deepseek"
    assert FileSettings(output_base_dir=tmp_path).output_base_dir == tmp_path
    assert ProcessingSettings(batch_size=7).batch_size == 7
    assert ProcessingSettings(BATCH_SIZE=8).batch_size == 8


@pytest.mark.parametrize("alias", ["OUTPUT_BASE_DIR", "OUTPUT_DIR"])
def test_output_directory_alias_loads_without_warning(tmp_path, caplog, alias):
    env = tmp_path / "config.env"
    env.write_text(
        f"API__GEMINI_MODEL=test\nFILES__{alias}={tmp_path}\n"
        "PROCESSING__BATCH_SIZE=6\nLOGGING__LOG_LEVEL=INFO\n", encoding="utf-8",
    )
    assert Settings.from_env_file(env).files.output_base_dir == tmp_path
    assert f"FILES__{alias}" not in caplog.text
    assert Settings._bare_field_hints()[alias] == f"FILES__{alias}"


@pytest.mark.parametrize("answer, expected", [
    ("", (0.08, 0.05, 0, 0)),
    ("bad", (0.08, 0.05, 0, 0)),
    ("1,2", (0.08, 0.05, 0, 0)),
    ("-1,0,0,0", (0.08, 0.05, 0, 0)),
    ("0", (0, 0, 0, 0)),
    ("0.1,0.2,0.3,0.4", (0.1, 0.2, 0.3, 0.4)),
])
def test_pdf_crop_margins(settings, monkeypatch, answer, expected):
    monkeypatch.setattr("builtins.input", lambda _: answer)
    get_user_strategy(settings)
    doc = settings.document
    assert (doc.margin_top, doc.margin_bottom, doc.margin_left, doc.margin_right) == expected


def test_missing_config_error_identifies_key():
    error = MissingConfigError("API__GEMINI_API_KEY")
    assert error.severity == ErrorSeverity.HIGH
    assert "API__GEMINI_API_KEY" in error.message
    assert "API__GEMINI_API_KEY" in error.suggestion


@pytest.mark.parametrize("value", [None, "   ", ""])
def test_openai_and_gemini_vision_reject_invalid_translation(settings, tmp_path, value):
    img = tmp_path / "page.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")

    openai_tr = OpenAICompatibleTranslator(settings, project_id="book", project_dir=tmp_path)
    with patch.object(openai_tr, "_chat_completions", return_value=json.dumps({"translation": value})):
        assert openai_tr._call_vision_api(str(img), "") == "[Failed: Invalid JSON Response]"

    settings.api.gemini_api_key = "test"
    settings.processing.enable_gemini_caching = False
    with patch("google.genai.Client"):
        gemini_tr = GeminiTranslator(settings, project_id="book", project_dir=tmp_path)
    fake_resp = Mock(text=json.dumps({"translation": value}))
    with patch("src.translator.engine_gemini.mimetypes.guess_type", return_value=("image/png", None)), \
         patch.object(gemini_tr, "_generate_content", return_value=fake_resp):
        assert gemini_tr._call_vision_api(str(img), "") == "[Failed: Invalid JSON Response]"


def test_gemini_cleanup_closes_client_and_clears_reference(settings):
    settings.api.gemini_api_key = "test"
    settings.processing.enable_gemini_caching = False
    with patch("google.genai.Client") as client:
        gemini_tr = GeminiTranslator(settings, project_id="book", project_dir=settings.files.output_base_dir)
        gemini_tr.cleanup()
        client.return_value.close.assert_called_once_with()
        assert gemini_tr._client is None


@pytest.mark.parametrize("engine", ["gemini", "openai", "agent"])
def test_vision_retries_transient_503_then_succeeds(settings, tmp_path, monkeypatch, engine):
    img = tmp_path / "page.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    err = APIError("model overloaded", status_code=503)
    sleeps = []

    if engine == "gemini":
        settings.api.gemini_api_key = "test"
        settings.processing.enable_gemini_caching = False
        monkeypatch.setattr("src.translator.engine_gemini.time.sleep", sleeps.append)
        monkeypatch.setattr("src.translator.engine_gemini.mimetypes.guess_type", lambda _: ("image/png", None))
        with patch("google.genai.Client"):
            tr = GeminiTranslator(settings, project_id="book", project_dir=tmp_path)
        side_effect = [err, Mock(text=json.dumps({"translation": "译文"}))]
        with patch.object(tr, "_generate_content", side_effect=side_effect) as call:
            assert tr._call_vision_api(str(img), "") == "译文"
        assert call.call_count == 2
    elif engine == "openai":
        monkeypatch.setattr("src.translator.engine_openai.time.sleep", sleeps.append)
        tr = OpenAICompatibleTranslator(settings, project_id="book", project_dir=tmp_path)
        side_effect = [err, json.dumps({"translation": "译文"})]
        with patch.object(tr, "_chat_completions", side_effect=side_effect) as call:
            assert tr._call_vision_api(str(img), "") == "译文"
        assert call.call_count == 2
    else:
        monkeypatch.setattr("src.translator.agent.shutil.which", lambda name: "/tmp/claude")
        monkeypatch.setattr("time.sleep", sleeps.append)
        tr = ClaudeAgentTranslator(settings, project_id="book", project_dir=tmp_path)
        side_effect = [err, json.dumps({"translation": "译文"})]
        with patch.object(tr, "_run_cli", side_effect=side_effect) as call:
            assert tr._call_vision_api(str(img), "") == "译文"
        assert call.call_count == 2

    assert sleeps == [2]


@pytest.mark.parametrize("engine", ["gemini", "openai", "agent"])
def test_vision_persistent_503_reraises_after_retries(settings, tmp_path, monkeypatch, engine):
    img = tmp_path / "page.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    err = RuntimeError("overloaded")
    err.code = 503
    sleeps = []

    if engine == "gemini":
        settings.api.gemini_api_key = "test"
        settings.processing.enable_gemini_caching = False
        monkeypatch.setattr("src.translator.engine_gemini.time.sleep", sleeps.append)
        monkeypatch.setattr("src.translator.engine_gemini.mimetypes.guess_type", lambda _: ("image/png", None))
        with patch("google.genai.Client"):
            tr = GeminiTranslator(settings, project_id="book", project_dir=tmp_path)
        with patch.object(tr, "_generate_content", side_effect=err) as call, pytest.raises(RuntimeError):
            tr._call_vision_api(str(img), "")
        assert call.call_count == 3
    elif engine == "openai":
        monkeypatch.setattr("src.translator.engine_openai.time.sleep", sleeps.append)
        tr = OpenAICompatibleTranslator(settings, project_id="book", project_dir=tmp_path)
        with patch.object(tr, "_chat_completions", side_effect=err) as call, pytest.raises(RuntimeError):
            tr._call_vision_api(str(img), "")
        assert call.call_count == 3
    else:
        monkeypatch.setattr("src.translator.agent.shutil.which", lambda name: "/tmp/claude")
        monkeypatch.setattr("time.sleep", sleeps.append)
        tr = ClaudeAgentTranslator(settings, project_id="book", project_dir=tmp_path)
        with patch.object(tr, "_run_cli", side_effect=err) as call, pytest.raises(RuntimeError):
            tr._call_vision_api(str(img), "")
        assert call.call_count == 3

    assert sleeps == [2, 4]


@pytest.mark.parametrize("engine", ["gemini", "openai", "agent"])
def test_vision_hard_401_reraises_without_retry(settings, tmp_path, monkeypatch, engine):
    img = tmp_path / "page.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    err = APIError("unauthorized", status_code=401)
    sleeps = []

    if engine == "gemini":
        settings.api.gemini_api_key = "test"
        settings.processing.enable_gemini_caching = False
        monkeypatch.setattr("src.translator.engine_gemini.time.sleep", sleeps.append)
        monkeypatch.setattr("src.translator.engine_gemini.mimetypes.guess_type", lambda _: ("image/png", None))
        with patch("google.genai.Client"):
            tr = GeminiTranslator(settings, project_id="book", project_dir=tmp_path)
        with patch.object(tr, "_generate_content", side_effect=err) as call, pytest.raises(APIError):
            tr._call_vision_api(str(img), "")
        assert call.call_count == 1
    elif engine == "openai":
        monkeypatch.setattr("src.translator.engine_openai.time.sleep", sleeps.append)
        tr = OpenAICompatibleTranslator(settings, project_id="book", project_dir=tmp_path)
        with patch.object(tr, "_chat_completions", side_effect=err) as call, pytest.raises(APIError):
            tr._call_vision_api(str(img), "")
        assert call.call_count == 1
    else:
        monkeypatch.setattr("src.translator.agent.shutil.which", lambda name: "/tmp/claude")
        monkeypatch.setattr("time.sleep", sleeps.append)
        tr = ClaudeAgentTranslator(settings, project_id="book", project_dir=tmp_path)
        with patch.object(tr, "_run_cli", side_effect=err) as call, pytest.raises(APIError):
            tr._call_vision_api(str(img), "")
        assert call.call_count == 1

    assert sleeps == []
