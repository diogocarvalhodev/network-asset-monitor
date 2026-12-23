from datetime import UTC, datetime
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)

from app.checks.policy import CheckKind

INTEGER_MAX = 2_147_483_647  # PostgreSQL integer


def _storable(value: str) -> str:
    # PostgreSQL text holds neither NUL nor unpaired surrogates, both valid in JSON.
    if any(char == "\x00" or "\ud800" <= char <= "\udfff" for char in value):
        raise ValueError("invalid character")
    return value


UtcDatetime = Annotated[datetime, AfterValidator(lambda value: value.astimezone(UTC))]
Name = Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_storable)]
TargetText = Annotated[str, Field(min_length=1, max_length=2048), AfterValidator(_storable)]
Positive = Annotated[StrictInt, Field(ge=1, le=INTEGER_MAX)]
TimeoutMs = Annotated[StrictInt, Field(ge=1, le=10_000)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssetCreate(Input):
    name: Name
    kind: CheckKind
    target: TargetText
    interval_s: Positive
    timeout_ms: TimeoutMs
    fail_threshold: Positive = 2
    recover_threshold: Positive = 2
    enabled: StrictBool = True


class AssetPatch(Input):
    """Only the fields sent are changed; null is not a value for any of them."""

    name: Name | None = None
    kind: CheckKind | None = None
    target: TargetText | None = None
    interval_s: Positive | None = None
    timeout_ms: TimeoutMs | None = None
    fail_threshold: Positive | None = None
    recover_threshold: Positive | None = None
    enabled: StrictBool | None = None

    @model_validator(mode="after")
    def refuse_null(self) -> "AssetPatch":
        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("fields cannot be null")
        return self


class Output(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Health(Output):
    status: str


class AssetOut(Output):
    id: int
    name: str
    kind: str
    target: str
    interval_s: int
    timeout_ms: int
    fail_threshold: int
    recover_threshold: int
    enabled: bool
    state: str
    fail_streak: int
    success_streak: int
    next_check_at: UtcDatetime


class CheckOut(Output):
    # attempt_id is deliberately absent: it is the claim token of the attempt.
    id: int
    at: UtcDatetime
    success: bool
    latency_ms: float | None
    error: str | None


class IncidentOut(Output):
    id: int
    asset_id: int
    opened_at: UtcDatetime
    closed_at: UtcDatetime | None
    reason: str
    close_reason: str | None


class Page[T](BaseModel):
    items: list[T]
    page: int
    size: int
    total: int
