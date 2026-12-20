"""OpenAI 兼容端点的模式识别与消息格式。"""
import json
from unittest.mock import patch

import pytest

from src.core.schema import (APISettings, FileSettings, LoggingSettings,
                             ProcessingSettings, Settings)
from src.translator.engine import OpenAICompatibleTranslator


def make_translator(base_url):
    settings = Settings.model_construct(
        api=APISettings.model_construct(
            translator_provider="openai-compatible", openai_base_url=base_url,
            openai_api_key="test-key", openai_model="deepseek-chat",
        ),
        files=FileSettings(),
        processing=ProcessingSettings(),
        logging=LoggingSettings(),
    )
    return OpenAICompatibleTranslator(settings)


@pytest.mark.parametrize("base_url, deepseek, local", [
    ("https://api.deepseek.com", True, False),
    ("https://api.deepseek.com/v1", True, False),
    ("http://localhost:11434", False, True),
    ("http://127.0.0.1:11434", False, True),
    ("https://api.openai.com/v1", False, False),
])
def test_deepseek_detection(base_url, deepseek, local):
    translator = make_translator(base_url)
    assert translator.is_deepseek is deepseek
    assert translator.is_local is local
    assert translator.use_long_text_mode is deepseek


@pytest.mark.parametrize("base_url, expected", [
    ("https://api.deepseek.com", [
        {"role": "user", "content": "Translate.\n\n" + "=" * 80 + "\n\nHello World"},
    ]),
    ("https://api.openai.com/v1", [
        {"role": "system", "content": "Translate."},
        {"role": "user", "content": "Hello World"},
    ]),
])
def test_long_text_mode_format(base_url, expected):
    translator = make_translator(base_url)
    response = '{"choices": [{"message": {"content": "你好世界"}}]}'
    with patch.object(translator, "_http_post_json", return_value=response) as post:
        translator._chat_completions("Translate.", "Hello World")
    payload = json.loads(post.call_args.args[1])
    assert payload["messages"] == expected
