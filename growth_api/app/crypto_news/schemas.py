"""Pydantic schemas for the Crypto News Intelligence Engine API."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


VerificationStatus = Literal[
    "unverified",
    "needs_review",
    "corroborated",
    "disputed",
    "verified",
    "archived",
]


class SourceCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    feed_url: str = Field(min_length=8, max_length=500)
    publisher: str = Field(default="", max_length=120)
    category: str = Field(default="general", max_length=60)
    feed_type: Literal["rss", "atom", "json"] = "rss"
    tier: int = Field(default=2, ge=1, le=3)
    reliability_weight: float = Field(default=0.70, ge=0.0, le=1.0)
    enabled: bool = True
    is_primary_source: bool = False
    fetch_interval_seconds: int = Field(default=600, ge=60, le=86400)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    feed_url: str | None = Field(default=None, min_length=8, max_length=500)
    publisher: str | None = Field(default=None, max_length=120)
    category: str | None = Field(default=None, max_length=60)
    feed_type: Literal["rss", "atom", "json"] | None = None
    tier: int | None = Field(default=None, ge=1, le=3)
    reliability_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    enabled: bool | None = None
    is_primary_source: bool | None = None
    fetch_interval_seconds: int | None = Field(default=None, ge=60, le=86400)


class StoryVerifyRequest(BaseModel):
    status: VerificationStatus = "verified"
    notes: str = Field(default="", max_length=4000)
    evidence_urls: list[str] = Field(default_factory=list)
    supporting_claims: list[str] = Field(default_factory=list)
    contradictory_claims: list[str] = Field(default_factory=list)


class StoryReviewRequest(BaseModel):
    editorial_notes: str = Field(default="", max_length=4000)
    verification_status: VerificationStatus | None = "needs_review"


class StoryArchiveRequest(BaseModel):
    reason: str = Field(default="", max_length=1000)


class CreateContentRequest(BaseModel):
    format: Literal["text", "carousel", "article"] = "text"
    angle: str = Field(default="educational", max_length=40)
    destination_ids: list[int] = Field(default_factory=list)
    channels: list[str] = Field(default_factory=list)
    async_job: bool = False


class CreateVideoRequest(BaseModel):
    pillar: str = Field(default="educational", max_length=40)
    length: Literal["", "short", "standard", "long"] = ""
    approve_script: bool = True
    voice: str = Field(default="", max_length=60)
    theme: str = Field(default="", max_length=60)
    ai_style: str = Field(default="", max_length=60)
    async_job: bool = False
