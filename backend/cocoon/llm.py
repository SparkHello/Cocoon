from __future__ import annotations

import json
import asyncio
import logging
import random
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import httpx

from .models import InstructionAction
from .secrets import CredentialStore


logger = logging.getLogger("cocoon.llm")


class LLMError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ParsedInstruction:
    lifecycle: str
    parse_confidence: float
    actions: list[InstructionAction]
    clarification: str | None = None
    parser: str = "fallback"

    @property
    def needs_confirmation(self) -> bool:
        return (
            self.lifecycle == "persistent"
            or len(self.actions) > 1
            or any(action.hard_filter for action in self.actions)
            or self.parse_confidence < 0.9
        )


class OpenAICompatibleAdapter:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None,
        client: httpx.AsyncClient | None = None,
    ):
        self.model = model
        self.enabled = bool(api_key)
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(20),
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
        )

    def _set_api_key(self, api_key: str | None) -> None:
        if api_key:
            self.client.headers["Authorization"] = f"Bearer {api_key}"
        else:
            self.client.headers.pop("Authorization", None)
        self.enabled = bool(api_key)

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    async def complete_json(
        self, messages: Sequence[Mapping[str, str]], *, max_tokens: int = 800
    ) -> dict[str, Any]:
        if not self.enabled:
            raise LLMError("cloud adapter is disabled")
        response: httpx.Response | None = None
        try:
            for attempt in range(2):
                response = await self.client.post(
                    "/chat/completions",
                    json={
                        "model": self.model,
                        "messages": list(messages),
                        "temperature": 0,
                        "max_tokens": max_tokens,
                        "response_format": {"type": "json_object"},
                    },
                )
                if response.status_code in {429, 500, 503} and attempt == 0:
                    await asyncio.sleep(random.uniform(0.15, 0.45))
                    continue
                response.raise_for_status()
                break
            if response is None:
                raise LLMError("cloud model request did not run")
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                raise ValueError("JSON root must be object")
            return parsed
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise LLMError("cloud model returned an unusable response") from exc


class DeepSeekAdapter(OpenAICompatibleAdapter):
    def __init__(
        self,
        *,
        model: str = "deepseek-v4-flash",
        base_url: str = "https://api.deepseek.com",
        credentials: CredentialStore | None = None,
        client: httpx.AsyncClient | None = None,
        enabled: bool = True,
    ):
        store = credentials or CredentialStore()
        self._credential_store = store
        self._credential_name = "deepseek_api_key"
        super().__init__(
            base_url=base_url,
            model=model,
            api_key=store.get("deepseek_api_key") if enabled else None,
            client=client,
        )

    def credential_available(self) -> bool:
        return bool(self._credential_store.get(self._credential_name))

    def set_enabled(self, enabled: bool) -> None:
        api_key = self._credential_store.get(self._credential_name) if enabled else None
        if enabled and not api_key:
            raise LLMError("DeepSeek credential is missing from Windows Credential Manager")
        self._set_api_key(api_key)


class KimiAdapter(OpenAICompatibleAdapter):
    def __init__(
        self,
        *,
        model: str = "kimi-k2.6",
        base_url: str = "https://api.moonshot.cn/v1",
        credentials: CredentialStore | None = None,
        client: httpx.AsyncClient | None = None,
        enabled: bool = True,
    ):
        store = credentials or CredentialStore()
        self._credential_store = store
        self._credential_name = "kimi_api_key"
        super().__init__(
            base_url=base_url,
            model=model,
            api_key=store.get("kimi_api_key") if enabled else None,
            client=client,
        )

    def credential_available(self) -> bool:
        return bool(self._credential_store.get(self._credential_name))

    def set_enabled(self, enabled: bool) -> None:
        api_key = self._credential_store.get(self._credential_name) if enabled else None
        if enabled and not api_key:
            raise LLMError("Kimi credential is missing from Windows Credential Manager")
        self._set_api_key(api_key)


class DeterministicLLM:
    """Privacy-preserving and testable fallback for parsing and question wording."""

    TEMPORARY_MARKERS = ("今天", "这次", "下一次", "下一轮", "暂时", "现在")
    PERSISTENT_MARKERS = ("以后", "长期", "总是", "一直", "永远", "往后", "从今")
    NEGATIVE_MARKERS = ("不喜欢", "不要", "少来", "讨厌", "避开", "不想看", "跳过")
    HARD_MARKERS = ("完全不要", "永远不要", "屏蔽", "过滤掉", "绝对不看")

    def lifecycle(self, text: str, default: str = "persistent") -> str:
        # 显式持久词优先于临时词（"从现在起以后都…"是持久语义）；
        # 两类词都没有时由调用方的语境决定默认值。
        if any(marker in text for marker in self.PERSISTENT_MARKERS):
            return "persistent"
        if any(marker in text for marker in self.TEMPORARY_MARKERS):
            return "next_run"
        return default if default in {"next_run", "persistent"} else "persistent"

    def parse_instruction(self, text: str, default_lifecycle: str = "persistent") -> ParsedInstruction:
        normalized = " ".join(text.strip().split())
        lifecycle = self.lifecycle(normalized, default_lifecycle)
        polarity = "negative" if any(marker in normalized for marker in self.NEGATIVE_MARKERS) else "positive"
        hard_filter = polarity == "negative" and any(marker in normalized for marker in self.HARD_MARKERS)
        mappings = [
            ("MC生存", ("mc 生存", "mc生存", "我的世界生存")),
            ("太肝", ("太肝", "肝度高", "肝的")),
            ("轻松", ("轻松", "下饭", "休闲")),
            ("长篇", ("长篇", "长视频", "超长")),
            ("短视频", ("短视频", "短一点", "短的")),
        ]
        scopes = [canonical for canonical, words in mappings if any(word in normalized.casefold() for word in words)]
        actions: list[InstructionAction] = []
        for scope in scopes[:3]:
            actions.append(
                InstructionAction(
                    polarity=polarity,
                    scope_type="semantic" if scope != "MC生存" else "tag",
                    scope_value=scope,
                    condition="" if scope != "太肝" else "投入度高、重复劳动或长篇连载",
                    weight=0.85 if hard_filter else 0.7,
                    hard_filter=hard_filter,
                )
            )
        up_match = re.search(r"(?:喜欢|想看)([^，。！？]{1,24}?)(?:这个|这位)?\s*(?:up|UP|主播)?(?:的风格|的视频)", normalized)
        if up_match and len(actions) < 3:
            actions.append(
                InstructionAction(
                    polarity="positive",
                    scope_type="up",
                    scope_value=up_match.group(1).strip(),
                    weight=0.75,
                )
            )
        if not actions:
            cleaned = normalized
            for marker in (
                *self.TEMPORARY_MARKERS, *self.PERSISTENT_MARKERS,
                *self.NEGATIVE_MARKERS, *self.HARD_MARKERS,
            ):
                cleaned = cleaned.replace(marker, "")
            cleaned = cleaned.strip(" ，。！？点来给我看") or normalized
            actions.append(
                InstructionAction(
                    polarity=polarity,
                    scope_type="semantic",
                    scope_value=cleaned[:80],
                    weight=0.65,
                    hard_filter=hard_filter,
                )
            )
            confidence = 0.68
        else:
            confidence = 0.95 if len(actions) == 1 else 0.86
        clarification = "你希望我偏向还是避开这类视频？" if confidence < 0.7 else None
        return ParsedInstruction(lifecycle, confidence, actions, clarification)

    def question(self, reason: str, clicked_title: str, skipped_count: int) -> dict[str, Any]:
        question = f"你跳过了 {skipped_count} 个相似视频，但点开了《{clicked_title}》。主要区别是什么？"
        options = [
            {"id": "effort", "label": "不喜欢太肝或太长"},
            {"id": "up_style", "label": "更喜欢这个 UP 的风格"},
            {"id": "packaging", "label": "标题或封面更吸引我"},
        ]
        return {"question": question, "options": options, "reason": reason}


async def parse_with_fallback(
    text: str,
    *,
    deepseek: DeepSeekAdapter | None,
    fallback: DeterministicLLM,
    default_lifecycle: str = "persistent",
) -> ParsedInstruction:
    lifecycle = fallback.lifecycle(text, default_lifecycle)
    if not deepseek or not deepseek.enabled:
        return fallback.parse_instruction(text, default_lifecycle)
    try:
        payload = await deepseek.complete_json(
            [
                {
                    "role": "system",
                    "content": (
                        "把单用户的视频偏好指令拆成最多3个原子动作。只返回JSON："
                        "{parse_confidence,actions:[{polarity,scope_type,scope_value,condition,"
                        "exceptions,weight,hard_filter}]}。字段约束：polarity 只能是 positive 或 "
                        "negative；scope_type 只能是 tag、up、tname、duration、semantic 之一，"
                        "拿不准就用 semantic；condition 没有内容时用空字符串；exceptions 没有内容"
                        "时用空数组，不要输出 null；weight 是 0 到 1 的数字。"
                        "不要加入用户未表达的偏好。"
                    ),
                },
                {"role": "user", "content": text},
            ]
        )
        actions = [InstructionAction.model_validate(item) for item in payload.get("actions", [])[:3]]
        confidence = float(payload.get("parse_confidence", 0))
        if not actions or not 0 <= confidence <= 1:
            raise ValueError("invalid parsed instruction")
        clarification = "我没有完全理解，你希望我偏向还是避开哪类视频？" if confidence < 0.7 else None
        return ParsedInstruction(lifecycle, confidence, actions, clarification, parser="deepseek")
    except (LLMError, ValueError, TypeError) as exc:
        # 静默兜底曾掩盖过云端解析长期失效；至少在日志里留下原因类型。
        logger.warning(
            "cloud instruction parse fell back to the deterministic parser: %s",
            type(exc).__name__,
        )
        return fallback.parse_instruction(text, default_lifecycle)
