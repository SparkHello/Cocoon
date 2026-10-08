from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .util import extract_bvid, now_ms


class APIModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class EventType(StrEnum):
    IMPRESSION = "IMPRESSION"
    SERIOUS_IMPRESSION = "SERIOUS_IMPRESSION"
    CLICK = "CLICK"
    LIKE = "LIKE"
    COIN = "COIN"
    FAVORITE = "FAVORITE"
    COMMENT = "COMMENT"
    FOLLOW = "FOLLOW"
    TRIPLE = "TRIPLE"
    VOTE = "VOTE"
    LESS = "LESS"
    DISLIKE = "DISLIKE"
    WATCH = "WATCH"
    SATISFACTION = "SATISFACTION"
    POLICY_FEEDBACK = "POLICY_FEEDBACK"


class ClientEvent(APIModel):
    event_id: str = Field(min_length=1, max_length=128)
    impression_id: str = Field(min_length=1, max_length=128)
    event_type: EventType
    client_ts: int = Field(default_factory=now_ms, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("event_type", mode="before")
    @classmethod
    def normalize_event_type(cls, value: Any) -> Any:
        aliases = {
            "EXPOSURE": EventType.IMPRESSION,
            "SERIOUS_EXPOSURE": EventType.SERIOUS_IMPRESSION,
            "DOWNRANK": EventType.LESS,
            "COLLECT": EventType.FAVORITE,
            "FAVOURITE": EventType.FAVORITE,
            "THREE_LINK": EventType.TRIPLE,
        }
        return aliases.get(str(value).upper(), str(value).upper())

    @field_validator("client_ts", mode="before")
    @classmethod
    def normalize_seconds(cls, value: Any) -> int:
        if isinstance(value, str) and not value.isdigit():
            try:
                return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
            except ValueError as exc:
                raise ValueError("client_ts 必须是 Unix 时间或 ISO-8601") from exc
        numeric = int(value)
        return numeric * 1000 if numeric and numeric < 10_000_000_000 else numeric


class EventBatchRequest(APIModel):
    events: list[ClientEvent] = Field(min_length=1, max_length=500)


class EventError(APIModel):
    event_id: str
    error: str
    retryable: bool = False


class EventBatchResponse(APIModel):
    accepted: int
    duplicates: int
    errors: list[EventError] = Field(default_factory=list)


VerifiedInteractionName = Literal[
    "LIKE", "COIN", "FAVORITE", "COMMENT", "FOLLOW", "TRIPLE", "VOTE"
]


class InteractionStateRequest(APIModel):
    bvids: list[str] = Field(min_length=1, max_length=100)

    @field_validator("bvids")
    @classmethod
    def normalize_bvids(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for value in values:
            bvid = extract_bvid(value)
            if not bvid:
                raise ValueError(f"invalid bvid: {value}")
            canonical = bvid
            if canonical not in seen:
                seen.add(canonical)
                normalized.append(bvid)
        return normalized


class InteractionStateItem(APIModel):
    bvid: str
    active: list[VerifiedInteractionName] = Field(default_factory=list)


class InteractionStateResponse(APIModel):
    items: list[InteractionStateItem]


class Video(APIModel):
    bvid: str
    title: str
    up_mid: int | None = None
    up_name: str = ""
    duration: int = 0
    tname: str = ""
    tags: list[str] = Field(default_factory=list)
    cover_url: str = ""
    source: str = "manual"
    url: str = ""
    stat: dict[str, Any] = Field(default_factory=dict)
    cid: int | None = None
    pubdate: int | None = None


class FeedRunRequest(APIModel):
    mode: Literal["auto", "shadow", "interleaving", "mine"] = "auto"
    limit: int = Field(default=12, ge=1, le=24)
    manual_bvids: list[str] = Field(default_factory=list, max_length=24)
    manual_probe: bool = False


class ManualCandidate(APIModel):
    bvid: str | None = None
    url: str | None = None
    title: str | None = None
    up_mid: int | None = None
    up_name: str = ""
    duration: int = Field(default=0, ge=0)
    tname: str = ""
    tags: list[str] = Field(default_factory=list)
    cover_url: str = ""
    cid: int | None = None
    pubdate: int | None = None

    @model_validator(mode="after")
    def derive_and_validate_bvid(self) -> "ManualCandidate":
        self.bvid = extract_bvid(self.bvid) or extract_bvid(self.url)
        if not self.bvid:
            raise ValueError("需要有效的 BVID 或 B 站视频 URL")
        if not self.title:
            self.title = f"手动候选 {self.bvid}"
        return self


class ManualImportRequest(APIModel):
    items: list[ManualCandidate] = Field(default_factory=list, max_length=100)

    @model_validator(mode="before")
    @classmethod
    def accept_single_input(cls, value: Any) -> Any:
        if isinstance(value, dict) and value.get("input") and not value.get("items"):
            tokens = str(value["input"]).replace(",", "\n").splitlines()
            value = {**value, "items": [{"url": token.strip()} for token in tokens if token.strip()]}
        return value

    @model_validator(mode="after")
    def require_items(self) -> "ManualImportRequest":
        if not self.items:
            raise ValueError("至少提供一个候选")
        return self


class InstructionParseRequest(APIModel):
    text: str = Field(min_length=1, max_length=1000)
    # 由输入框语境决定：推荐页快捷框默认仅下一轮，管理页默认长期。
    default_lifecycle: Literal["next_run", "persistent"] = "persistent"


class InstructionAction(APIModel):
    polarity: Literal["positive", "negative"]
    scope_type: Literal["tag", "up", "tname", "duration", "cluster", "semantic"]
    scope_value: str
    condition: str = ""
    exceptions: list[dict[str, Any]] = Field(default_factory=list)
    weight: float = Field(default=0.7, ge=0, le=1)
    hard_filter: bool = False

    # 云模型会发明枚举外的 scope_type 并把空字段写成 null；这些小越界
    # 不应让整条指令退回关键词兜底解析器，宽容归一而不是拒绝。
    @field_validator("scope_type", mode="before")
    @classmethod
    def coerce_scope_type(cls, value: Any) -> Any:
        allowed = {"tag", "up", "tname", "duration", "cluster", "semantic"}
        normalized = str(value or "").strip().casefold()
        return normalized if normalized in allowed else "semantic"

    @field_validator("condition", mode="before")
    @classmethod
    def coerce_condition(cls, value: Any) -> Any:
        return "" if value is None else value

    @field_validator("exceptions", mode="before")
    @classmethod
    def coerce_exceptions(cls, value: Any) -> Any:
        return [] if value is None else value

    @field_validator("weight", mode="before")
    @classmethod
    def coerce_weight(cls, value: Any) -> Any:
        if value is None:
            return 0.7
        try:
            return min(1.0, max(0.0, float(value)))
        except (TypeError, ValueError):
            return 0.7


class InstructionParseResponse(APIModel):
    instruction_id: str
    text: str
    lifecycle: Literal["next_run", "persistent"]
    parse_confidence: float
    needs_confirmation: bool
    clarification: str | None = None
    actions: list[InstructionAction]


class InstructionConfirmRequest(APIModel):
    instruction_id: str
    confirmed: bool = True
    actions: list[InstructionAction] | None = None


class InstructionUndoRequest(APIModel):
    instruction_id: str


class RollbackRequest(APIModel):
    target_at: int = Field(ge=0)

    @field_validator("target_at")
    @classmethod
    def normalize_seconds(cls, value: int) -> int:
        return value * 1000 if value and value < 10_000_000_000 else value


class RollbackApplyRequest(RollbackRequest):
    preview_token: str = Field(min_length=16)


class QuestionAnswerRequest(APIModel):
    answer: str = Field(min_length=1, max_length=1000)
    option_id: str | None = None


class CloudSettingsRequest(APIModel):
    deepseek_enabled: bool
    kimi_enabled: bool


class PhaseOverrideRequest(APIModel):
    phase: str | None = None


class WatchHistoryItem(APIModel):
    bvid: str
    cid: int | None = None
    progress: int
    duration: int
    viewed_at: int
    source_id: str | None = None


class PreferenceUpdateRequest(APIModel):
    weight: float | None = Field(default=None, ge=0, le=1)
    hard_filter: bool | None = None


class PreferenceManualRequest(APIModel):
    polarity: Literal["positive", "negative"] = "positive"
    scope_type: Literal["tag", "up", "tname", "duration", "cluster", "semantic"] = "tag"
    scope_value: str = Field(min_length=1, max_length=200)
    weight: float = Field(default=0.7, ge=0, le=1)
    hard_filter: bool = False
    lifecycle: Literal["next_run", "persistent"] = "persistent"
    condition: str = ""
    exceptions: list[dict[str, Any]] = Field(default_factory=list)
