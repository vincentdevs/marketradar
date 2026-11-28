from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Generic, Literal, TypeVar
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, field_validator


def utcnow() -> datetime:
    return datetime.now(UTC)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SignalType(StrEnum):
    hiring = "hiring"
    funding = "funding"
    expansion = "expansion"
    leadership = "leadership"
    product_launch = "product_launch"
    technology = "technology"
    intent = "intent"
    churn_risk = "churn_risk"
    website_change = "website_change"
    news = "news"
    custom = "custom"


class ReviewStatus(StrEnum):
    new = "new"
    qualified = "qualified"
    dismissed = "dismissed"
    actioned = "actioned"


class SourceKind(StrEnum):
    rss = "rss"
    greenhouse = "greenhouse"
    lever = "lever"
    webpage = "webpage"


class Profile(Model):
    name: str = Field(default="Default", min_length=1, max_length=100)
    offering: str = Field(default="", max_length=2000)
    include_terms: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=50
    )
    exclude_terms: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=50
    )
    target_tags: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=30
    )
    minimum_score: int = Field(default=40, ge=0, le=100)
    half_life_days: float = Field(default=14, ge=1, le=365)
    weights: dict[SignalType, Annotated[int, Field(ge=0, le=60)]] = Field(
        default_factory=lambda: {
            SignalType.hiring: 30,
            SignalType.funding: 30,
            SignalType.expansion: 30,
            SignalType.leadership: 25,
            SignalType.product_launch: 25,
            SignalType.technology: 25,
            SignalType.intent: 40,
            SignalType.churn_risk: 40,
            SignalType.website_change: 15,
            SignalType.news: 10,
            SignalType.custom: 10,
        }
    )


def public_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
        or parsed.port not in (None, 443)
    ):
        raise ValueError("Use an absolute HTTPS URL without credentials, fragment or a custom port")
    return value


class AccountInput(Model):
    domain: str = Field(min_length=3, max_length=253)
    name: str = Field(min_length=1, max_length=200)
    tags: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=30
    )
    suppressed: bool = False

    @field_validator("domain")
    @classmethod
    def valid_domain(cls, value: str) -> str:
        value = value.lower().strip().rstrip(".").encode("idna").decode()
        if not re.fullmatch(r"(?=.{3,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value):
            raise ValueError("domain must be a hostname such as example.com, without a scheme or path")
        return value


class Account(AccountInput):
    id: str
    created_at: datetime
    updated_at: datetime


class SourceInput(Model):
    name: str = Field(min_length=1, max_length=200)
    kind: SourceKind
    account_id: str
    url: str = Field(max_length=2000)
    signal_type: SignalType = SignalType.news
    include_terms: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=30
    )
    selector: str | None = Field(default=None, max_length=300)
    # Required for webpage monitoring; records the operator's source-specific terms review.
    terms_url: str | None = Field(default=None, max_length=2000)
    terms_reviewed_at: datetime | None = None
    automation_allowed: bool = False

    @field_validator("url", "terms_url")
    @classmethod
    def valid_url(cls, value: str | None) -> str | None:
        return public_url(value) if value is not None else None

    @field_validator("terms_reviewed_at")
    @classmethod
    def aware_review(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value > utcnow()):
            raise ValueError("terms_reviewed_at must be timezone-aware and not in the future")
        return value


class ScheduleInput(Model):
    cron: str = "0 */6 * * *"
    timezone: str = "Europe/Zurich"
    enabled: bool = True

    @field_validator("cron")
    @classmethod
    def valid_cron(cls, value: str) -> str:
        if len(value.split()) != 5 or not croniter.is_valid(value):
            raise ValueError("Use a valid five-field cron expression")
        # Scheduling faster than five minutes is unnecessary for these public sources.
        ticks = croniter(value, utcnow())
        previous = ticks.get_next(datetime)
        for _ in range(20):
            following = ticks.get_next(datetime)
            if (following - previous).total_seconds() < 300:
                raise ValueError("Schedules must be at least five minutes apart")
            previous = following
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Use an IANA timezone such as Europe/Zurich") from None
        return value


class Source(SourceInput):
    id: str
    schedule: ScheduleInput | None = None
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    created_at: datetime


class SignalInput(Model):
    account_id: str
    signal_type: SignalType
    title: str = Field(min_length=1, max_length=500)
    summary: str = Field(min_length=1, max_length=5000)
    evidence_url: str = Field(max_length=2000)
    external_id: str = Field(min_length=1, max_length=1000)
    provider: str = Field(min_length=1, max_length=100)
    occurred_at: datetime | None = None
    evidence_quality: Literal["observed", "reported"] = "reported"

    @field_validator("evidence_url")
    @classmethod
    def valid_evidence_url(cls, value: str) -> str:
        return public_url(value)

    @field_validator("occurred_at")
    @classmethod
    def valid_date(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value > utcnow()):
            raise ValueError("occurred_at must be timezone-aware and not in the future")
        return value


class ScoreReason(Model):
    rule: str
    points: float
    detail: str


class Signal(SignalInput):
    id: str
    source_id: str | None = None
    observed_at: datetime
    last_seen_at: datetime
    status: ReviewStatus = ReviewStatus.new
    review_note: str = ""
    version: int = 1
    score: int
    score_version: str = "rules-v1"
    score_reasons: list[ScoreReason]
    scored_at: datetime
    suppressed: bool
    content_trust: Literal["untrusted_source_data"] = "untrusted_source_data"


class Run(Model):
    id: str
    source_id: str
    status: Literal["running", "succeeded", "failed", "interrupted"]
    started_at: datetime
    finished_at: datetime | None = None
    fetched: int = 0
    inserted: int = 0
    duplicates: int = 0
    filtered: int = 0
    error_code: str | None = None
    message: str | None = None


class ErrorDetail(Model):
    code: str
    message: str
    retryable: bool = False
    next_action: str


T = TypeVar("T")


class Result(Model, Generic[T]):
    schema_version: Literal["1.0"] = "1.0"
    ok: bool = True
    data: T | None = None
    error: ErrorDetail | None = None
    next_cursor: str | None = None
    warnings: list[str] = Field(default_factory=list)


class Health(Model):
    server_version: str
    database_ready: bool
    accounts: int
    sources: int
    signals: int
    schedules_enabled: int
    worker_last_seen_at: datetime | None
    worker_healthy: bool
    outbound_delivery: Literal["not_implemented"] = "not_implemented"


class RankedAccount(Model):
    account: Account
    score: int
    qualifying_signals: int
    latest_signal_at: datetime | None
    top_signals: list[Signal]
    next_action: str


class AccountBrief(Model):
    account: Account
    offering: str
    signals: list[Signal]
    recommended_action: str
    caveats: list[str]


class Counts(Model):
    inserted: int
    duplicates: int


class Export(Model):
    format: Literal["jsonl"] = "jsonl"
    records: int
    jsonl: str
