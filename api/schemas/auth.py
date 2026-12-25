"""Pydantic schemas for authentication and user profile responses."""

import datetime

from pydantic import BaseModel, ConfigDict, Field


class RegisterRequest(BaseModel):
    """Payload for registering a new user account."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=1, max_length=120)


class LoginRequest(BaseModel):
    """Payload for user login."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class UserPublic(BaseModel):
    """Public user representation that never exposes password hashes."""

    model_config = ConfigDict(extra="forbid")

    id: str
    email: str
    full_name: str
    is_active: bool
    created_at: datetime.datetime


class AuthTokenData(BaseModel):
    """Authentication token and user profile returned on register/login."""

    model_config = ConfigDict(extra="forbid")

    access_token: str
    token_type: str = "bearer"
    expires_at: datetime.datetime
    user: UserPublic


class UserDataResetRequest(BaseModel):
    """Explicit two-step confirmation payload for resetting user workspace data."""

    model_config = ConfigDict(extra="forbid")

    confirm: bool
    confirmation_phrase: str = Field(min_length=1, max_length=64)


class UserDataResetData(BaseModel):
    """Result or in-progress status of resetting LabBuddy workspace data for the caller."""

    model_config = ConfigDict(extra="forbid")

    operation_id: str | None = None
    status: str = "COMPLETED"
    phase: str = "COMPLETED"
    reset_completed: bool
    account_retained: bool
    other_sessions_revoked: bool


class ResetOperationStatusData(BaseModel):
    """Read-only status view of an owned durable reset-operation journal record."""

    model_config = ConfigDict(extra="forbid")

    operation_id: str
    status: str
    phase: str
    attempt_count: int
    last_failure_code: str | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    completed_at: datetime.datetime | None = None
