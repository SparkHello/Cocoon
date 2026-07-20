from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from backend.cocoon.llm import (
    DeepSeekAdapter,
    DeterministicLLM,
    LLMError,
    parse_with_fallback,
)


class _Credentials:
    def get(self, name: str) -> str | None:
        return "test-key-never-log" if name == "deepseek_api_key" else None


def _response_transport(*, status: int = 200, content: str = "not-json") -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "limited"}})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}]},
        )

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport",
    [
        _response_transport(content="this is not JSON"),
        _response_transport(status=429),
        _response_transport(content='{"parse_confidence": 0.95, "actions": []}'),
    ],
    ids=["malformed-json", "rate-limited", "invalid-shape"],
)
async def test_instruction_parser_falls_back_when_cloud_output_is_unusable(
    transport: httpx.MockTransport,
) -> None:
    client = httpx.AsyncClient(transport=transport, base_url="https://deepseek.invalid")
    adapter = DeepSeekAdapter(
        credentials=_Credentials(),
        client=client,
        base_url="https://deepseek.invalid",
    )
    try:
        parsed = await parse_with_fallback(
            "我不喜欢太肝的 MC",
            deepseek=adapter,
            fallback=DeterministicLLM(),
        )
    finally:
        await client.aclose()

    assert parsed.lifecycle == "persistent"
    assert parsed.actions
    assert parsed.actions[0].polarity == "negative"
    assert parsed.actions[0].scope_value in {"太肝", "MC生存"}
    assert parsed.needs_confirmation is True


@pytest.mark.asyncio
async def test_cloud_actions_with_unknown_enum_and_nulls_are_normalized() -> None:
    """真实抓包场景：模型返回枚举外的 scope_type 和 null 字段，不得整句退回兜底。"""
    content = json.dumps(
        {
            "parse_confidence": 0.9,
            "actions": [
                {
                    "polarity": "negative", "scope_type": "category",
                    "scope_value": "快餐式游戏剪辑", "condition": None,
                    "exceptions": None, "weight": 0.6, "hard_filter": False,
                },
                {
                    "polarity": "positive", "scope_type": "category",
                    "scope_value": "有深度的硬核技术解析", "condition": None,
                    "exceptions": None, "weight": 0.7, "hard_filter": False,
                },
            ],
        },
        ensure_ascii=False,
    )
    client = httpx.AsyncClient(
        transport=_response_transport(content=content), base_url="https://deepseek.invalid"
    )
    adapter = DeepSeekAdapter(
        credentials=_Credentials(), client=client, base_url="https://deepseek.invalid"
    )
    try:
        parsed = await parse_with_fallback(
            "少给我推快餐式的游戏剪辑，多来一些有深度的硬核技术解析",
            deepseek=adapter,
            fallback=DeterministicLLM(),
        )
    finally:
        await client.aclose()

    assert parsed.parser == "deepseek"
    assert parsed.parse_confidence == pytest.approx(0.9)
    assert [action.polarity for action in parsed.actions] == ["negative", "positive"]
    assert all(action.scope_type == "semantic" for action in parsed.actions)
    assert parsed.actions[0].condition == ""
    assert parsed.actions[0].exceptions == []


@pytest.mark.asyncio
async def test_bad_json_is_redacted_behind_stable_llm_error() -> None:
    client = httpx.AsyncClient(
        transport=_response_transport(content="test-key-never-log {broken"),
        base_url="https://deepseek.invalid",
    )
    adapter = DeepSeekAdapter(credentials=_Credentials(), client=client)
    try:
        with pytest.raises(LLMError) as error:
            await adapter.complete_json([{"role": "user", "content": "hello"}])
    finally:
        await client.aclose()

    assert str(error.value) == "cloud model returned an unusable response"
    assert "test-key-never-log" not in str(error.value)


def test_parse_confidence_is_separate_from_preference_weight() -> None:
    parsed = DeterministicLLM().parse_instruction("今天来点轻松的")

    assert parsed.lifecycle == "next_run"
    assert parsed.parse_confidence == pytest.approx(0.95)
    assert parsed.actions[0].weight == pytest.approx(0.7)
    assert parsed.needs_confirmation is False


def test_lifecycle_uses_context_default_and_markers_override() -> None:
    llm = DeterministicLLM()

    assert llm.lifecycle("来一碗空岛生存", "next_run") == "next_run"
    assert llm.lifecycle("来一碗空岛生存", "persistent") == "persistent"
    assert llm.lifecycle("以后多来点空岛生存", "next_run") == "persistent"
    assert llm.lifecycle("这次来点轻松的", "persistent") == "next_run"
    assert llm.lifecycle("从现在起以后都别推恐怖游戏", "next_run") == "persistent"

    quick = llm.parse_instruction("来点轻松的", "next_run")
    assert quick.lifecycle == "next_run"
    assert quick.needs_confirmation is False
