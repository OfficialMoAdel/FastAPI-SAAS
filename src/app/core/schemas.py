"""Core shared Pydantic schemas (A-M7: kept deliberately).

Not stray: 11 modules import from here (health, posts, rate_limits, tiers,
users schemas + token-blacklist CRUD + auth schemas). These are the
cross-module contracts (health payloads, MessageResponse, UUID/Timestamp/
PersistentDeletion mixins, Token schemas, ErrorResponse) — the module-mixins
duplicate role that ``app/schemas/`` does not cover. ``app/schemas/`` holds
only admin jobs API schemas (see jobs.py).
"""

import uuid as uuid_pkg
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_serializer
from uuid6 import uuid7

HealthStatus = Literal["healthy", "degraded", "unhealthy"]
ReadinessStatus = Literal["healthy", "degraded", "unhealthy", "draining"]


class HealthCheck(BaseModel):
    status: HealthStatus
    environment: str
    version: str | None
    timestamp: str


class MessageResponse(BaseModel):
    """Generic message response schema."""

    message: str


class ReadyCheck(BaseModel):
    status: ReadinessStatus
    environment: str
    version: str | None
    app: str
    database: str
    redis: str
    queue: str
    events: str
    timestamp: str


# -------------- mixins --------------
class UUIDSchema(BaseModel):
    uuid: uuid_pkg.UUID = Field(default_factory=uuid7)


class TimestampSchema(BaseModel):
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))
    updated_at: datetime | None = Field(default=None)

    @field_serializer("created_at")
    def serialize_dt(self, created_at: datetime | None, _info: Any) -> str | None:
        if created_at is not None:
            return created_at.isoformat()

        return None

    @field_serializer("updated_at")
    def serialize_updated_at(self, updated_at: datetime | None, _info: Any) -> str | None:
        if updated_at is not None:
            return updated_at.isoformat()

        return None


class PersistentDeletion(BaseModel):
    deleted_at: datetime | None = Field(default=None)
    is_deleted: bool = False

    @field_serializer("deleted_at")
    def serialize_dates(self, deleted_at: datetime | None, _info: Any) -> str | None:
        if deleted_at is not None:
            return deleted_at.isoformat()

        return None


# -------------- token --------------
class Token(BaseModel):
    access_token: str
    token_type: str


class TokenData(BaseModel):
    username_or_email: str
    jti: str | None = None  # Unique token identifier for blacklist tracking
    tier_id: int | None = None  # For Zero-DB rate limiting
    absolute_exp: float | None = None  # Absolute session expiration timestamp
    exp: float | None = None  # JWT exp claim; bounds degraded session validation
    token_version: int = 0
    sid: str | None = None  # A3: stable session id shared by access+refresh tokens
    iat: float | None = None  # A2: original login iat, preserved through rotation
    # §9: the verified payload, carried so a caller that needs claims TokenData
    # does not expose can read them without a SECOND signature verification.
    # `verify_token` already decoded and verified this dict; re-decoding the
    # same token (as the refresh path used to) paid the full crypto cost twice.
    # Excluded from serialization so it never reaches a response.
    raw_payload: dict[str, Any] | None = Field(default=None, exclude=True)


class TokenBlacklistBase(BaseModel):
    token: str
    expires_at: datetime
    tenant_id: uuid_pkg.UUID


class TokenBlacklistRead(TokenBlacklistBase):
    id: int


class TokenBlacklistCreate(TokenBlacklistBase):
    pass


class TokenBlacklistUpdate(TokenBlacklistBase):
    pass


# -------------- error response --------------
class ErrorDetail(BaseModel):
    """Detailed error information for API responses."""

    code: str = Field(..., description="Error code from ErrorCode class")
    message: str = Field(..., description="Human-readable error message")
    details: dict | None = Field(default=None, description="Optional additional context")
    request_id: str | None = Field(default=None, description="Request ID for tracing")


class ErrorResponse(BaseModel):
    """Standardized error response schema for OpenAPI documentation.

    Example:
        {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Request validation failed",
                "details": {"fields": [...]},
                "request_id": "uuid"
            },
            "detail": "Request validation failed"
        }
    """

    error: ErrorDetail
    detail: str = Field(..., description="Backward-compatible detail message")
