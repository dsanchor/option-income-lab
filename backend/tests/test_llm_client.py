"""Azure chat clients must support tools on newer reasoning models."""

import pytest

from src.llm import LlmConfig, create_async_chat_client, temperature_options


@pytest.mark.parametrize(
    "model",
    ["gpt-5.6-luna", "gpt-5.6-sol", "gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol",
     "gpt-6.3-astra", "o3-mini"],
)
def test_reasoning_models_omit_temperature(model):
    assert temperature_options(model, 0.2) == {}


@pytest.mark.parametrize(
    "model", ["gpt-5.4-mini", "gpt-5.4", "gpt-4o", "gemini-2.5-pro", "model-router"]
)
def test_other_models_keep_temperature(model):
    assert temperature_options(model, 0.2) == {"temperature": 0.2}


def test_azure_client_uses_stateless_responses_api(monkeypatch):
    from agent_framework.openai import OpenAIChatClient

    seen = {}
    monkeypatch.setattr(
        OpenAIChatClient,
        "_inner_get_response",
        lambda self, *, messages, options, stream=False, **kwargs: seen.update(options),
    )
    client = create_async_chat_client(
        "gpt-6.2-sol", LlmConfig("azure", "key", "https://example.openai.azure.com")
    )
    client._inner_get_response(messages=[], options={"max_tokens": 5})

    assert isinstance(client, OpenAIChatClient)
    assert client.STORES_BY_DEFAULT is False
    assert seen == {"max_tokens": 5, "store": False}
