"""离线验证翻译阶段切换、请求内容与响应解析。"""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from src.core.schema import (APISettings, ContentSegment, FileSettings,
                             LoggingSettings, ProcessingSettings, Settings)
from src.translator.engine import (GeminiTranslator, OpenAICompatibleTranslator,
                                   _normalize_translation_list)
from src.translator.fallback import FallbackTranslator
from src.utils.ui import load_modes_config

CONFIG = Path(__file__).resolve().parents[1] / "config"


@pytest.fixture
def settings(tmp_path):
    modes = load_modes_config(CONFIG / "modes.json")
    return Settings.model_construct(
        api=APISettings.model_construct(
            translator_provider="deepseek", openai_base_url="https://api.deepseek.com",
            openai_api_key="test-key", openai_model="deepseek-chat", gemini_api_key="test-key",
        ),
        files=FileSettings.model_construct(output_base_dir=tmp_path),
        processing=ProcessingSettings.model_construct(
            translation_mode="3", translation_mode_entity=modes["3"], enable_gemini_caching=False,
        ),
        logging=LoggingSettings(),
    )


@pytest.fixture
def segments():
    return [
        ContentSegment(segment_id=1, original_text="The Real resists symbolization."),
        ContentSegment(segment_id=2, original_text="Ideology interpellates individuals."),
    ]


def response(content):
    return json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]})


@pytest.fixture
def deepseek(settings):
    translator = OpenAICompatibleTranslator(settings)
    translations = [{"id": 1, "translation": "译一"}, {"id": 2, "translation": "译二"}]
    with patch.object(translator, "_http_post_json", return_value=response({"translations": translations})) as post:
        yield translator, post


def user_message(post):
    messages = json.loads(post.call_args.args[1])["messages"]
    assert len(messages) == 1
    assert messages[0]["role"] == "user"
    return messages[0]["content"]


def test_pretranslation_prompt(deepseek, segments):
    translator, post = deepseek
    assert translator._translate_text_batch(segments, context="prev source text") == ["译一", "译二"]
    message = user_message(post)
    assert "Academic Translation Specialist" in message
    assert "# ACTIVE TRANSLATION MODE" not in message
    assert "# MANDATORY GLOSSARY" not in message
    assert "\nN/A\n" not in message

    translator._translate_text_batch(segments, context="", glossary={"the Real": "实在界"})
    message = user_message(post)
    assert "No Context" not in message
    assert "- **the Real**: 实在界" in message


def test_formal_translation_prompt(deepseek, segments):
    translator, post = deepseek
    glossary = {"the Real": "实在界", "interpellation": "询唤"}
    translator.begin_formal_translation(glossary)
    prefixes = []
    for context in ("ctx batch A", "ctx batch B totally different"):
        translator._translate_text_batch(segments, context=context, glossary=glossary)
        message = user_message(post)
        prefix = message[:message.index(context)]
        assert "# ACTIVE TRANSLATION MODE" in prefix and "Critical Theory" in prefix
        assert "# MANDATORY GLOSSARY" in prefix
        assert "- **the Real**: 实在界" in prefix
        assert message.count("- **the Real**: 实在界") == 1
        assert "\nN/A\n" not in message
        prefixes.append(prefix)
    assert prefixes[0] == prefixes[1]

    titles = {"Chapter One": "第一章"}
    post.return_value = response(titles)
    assert translator.translate_titles(["Chapter One"]) == titles
    title_message = user_message(post)
    assert "# TRANSLATION PROMPT TEMPLATE" in title_message
    assert "# ACTIVE TRANSLATION MODE" in title_message
    assert "Chapter One" in title_message

    segments[0].translated_text = "实在界抗拒符号化。"
    post.return_value = response(glossary)
    assert translator.extract_glossary(segments) == glossary
    assert user_message(post).startswith("You output JSON only.")


def test_gemini_formal_translation_config(settings):
    with patch("google.genai.Client"):
        translator = GeminiTranslator(settings)
    before = translator._base_generation_config.system_instruction
    assert "# ACTIVE TRANSLATION MODE" not in before
    assert "# MANDATORY GLOSSARY" not in before
    translator.begin_formal_translation({"gaze": "凝视"})
    after = translator._base_generation_config.system_instruction
    assert "# ACTIVE TRANSLATION MODE" in after
    assert "# MANDATORY GLOSSARY" in after
    assert "- **gaze**: 凝视" in after


def test_fallback_replays_formal_phase(settings):
    glossary = {"suture": "缝合"}
    fallback = FallbackTranslator(settings, ["deepseek", "gemini"])
    fallback.begin_formal_translation(glossary)
    index, first = fallback._get_current()
    assert isinstance(first, OpenAICompatibleTranslator)
    assert first._formal_phase is True
    fallback._mark_failed(index, "hard", RuntimeError("provider unavailable"))
    with patch("google.genai.Client"):
        _, second = fallback._get_current()
    assert isinstance(second, GeminiTranslator)
    assert second._formal_phase is True
    assert second._formal_glossary == glossary


def test_translation_response_parser(settings):
    rows = [{"id": 1, "translation": "完整句子。"}, {"id": 2, "translation": "第二句"}]
    assert _normalize_translation_list({"translations": rows}) == rows
    assert _normalize_translation_list(rows) == rows
    assert _normalize_translation_list({"1": "甲", "2": "乙"}) == [
        {"id": "1", "translation": "甲"}, {"id": "2", "translation": "乙"},
    ]

    translator = OpenAICompatibleTranslator(settings)
    complete = json.dumps({"translations": rows}, ensure_ascii=False)
    assert translator._regex_fallback_for_list(complete) == rows
    truncated = '{"translations": [{"id": 1, "translation": "断在半'
    assert "翻译被截断" in translator._regex_fallback_for_list(truncated)[-1]["translation"]


def test_prompt_templates_have_no_placeholders():
    for name in ["system_instruction.md", "text_translation_prompt.md"]:
        text = (CONFIG / "prompts" / name).read_text(encoding="utf-8")
        assert "{context}" not in text, name
        assert "{input_json}" not in text, name
