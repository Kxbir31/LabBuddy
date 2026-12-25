"""Authentication and session management service."""

import datetime
import hashlib
import hmac
import logging
import secrets
import sqlite3
import threading
import time
import uuid
from collections import deque

from google.adk.sessions import BaseSessionService

from api.schemas.auth import UserDataResetData
from app.exceptions import (
    AuthenticationError,
    ConflictError,
    RateLimitError,
    ValidationAppError,
)
from database.models import StoredUser
from database.repository import ReportRepository
from services.application.reset_orchestrator import ResetOrchestrator

logger = logging.getLogger(__name__)

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 16
MIN_PASSWORD_LENGTH = 8


def hash_password(password: str) -> str:
    """Hash a plaintext password using scrypt with a random per-user salt."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
    )
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash in constant time."""
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False
    candidate = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
    )
    return hmac.compare_digest(candidate, expected)


def hash_session_token(token: str) -> str:
    """Hash a high-entropy opaque bearer token using SHA-256 for DB lookup."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AuthService:
    """Handles registration, login, token verification, and logout."""

    def __init__(
        self,
        repository: ReportRepository,
        session_ttl_hours: int = 24,
        session_service: BaseSessionService | None = None,
        reset_orchestrator: ResetOrchestrator | None = None,
    ) -> None:
        self.repository = repository
        self.session_ttl_hours = session_ttl_hours
        self.session_service = session_service
        self.reset_orchestrator = reset_orchestrator or ResetOrchestrator(
            repository=repository,
            session_service=session_service,
        )

    def register(
        self, email: str, password: str, full_name: str
    ) -> tuple[StoredUser, str, datetime.datetime]:
        """Register a new user account and create an initial session."""
        normalized_email = email.strip().lower()
        cleaned_name = full_name.strip()
        if not normalized_email or "@" not in normalized_email:
            raise ValidationAppError("A valid email address is required.")
        if not cleaned_name:
            raise ValidationAppError("Full name is required.")
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValidationAppError(
                f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
            )
        if self.repository.get_user_by_email(normalized_email) is not None:
            raise ConflictError("An account with this email already exists.")

        user_id = str(uuid.uuid4())
        pw_hash = hash_password(password)
        try:
            user = self.repository.create_user(
                user_id=user_id,
                email=normalized_email,
                full_name=cleaned_name,
                password_hash=pw_hash,
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("An account with this email already exists.") from exc
        token, expires_at = self._issue_session(user.id)
        return user, token, expires_at

    def login(
        self, email: str, password: str
    ) -> tuple[StoredUser, str, datetime.datetime]:
        """Authenticate user credentials and issue a fresh session token."""
        normalized_email = email.strip().lower()
        user = self.repository.get_user_by_email(normalized_email)
        if (
            user is None
            or not user.is_active
            or not verify_password(password, user.password_hash)
        ):
            raise AuthenticationError("Invalid email or password.")
        token, expires_at = self._issue_session(user.id)
        return user, token, expires_at

    def authenticate_token(self, token: str) -> StoredUser:
        """Validate bearer token against active, non-expired sessions."""
        if not token or not token.strip():
            raise AuthenticationError("Authentication credentials were not provided.")
        now = datetime.datetime.now(datetime.timezone.utc)
        session = self.repository.get_active_session(
            hash_session_token(token.strip()), now
        )
        if session is None:
            raise AuthenticationError("Invalid or expired session token.")
        user = self.repository.get_user_by_id(session.user_id)
        if user is None or not user.is_active:
            raise AuthenticationError("User account is inactive or unavailable.")
        return user

    def logout(self, token: str) -> None:
        """Revoke the supplied session token."""
        if token and token.strip():
            self.repository.revoke_session(hash_session_token(token.strip()))

    async def reset_user_data(
        self,
        user_id: str,
        current_token: str,
        *,
        confirm: bool,
        confirmation_phrase: str,
        idempotency_key: str | None = None,
    ) -> UserDataResetData:
        """Execute recoverable dual-DB workspace data reset with journal & mutation gates."""
        if not confirm or confirmation_phrase.strip() != "DELETE MY DATA":
            raise ValidationAppError(
                "Explicit confirmation and typed phrase 'DELETE MY DATA' are required."
            )
        return await self.reset_orchestrator.execute_reset(
            user_id=user_id,
            keep_token_hash=hash_session_token(current_token.strip()),
            idempotency_key=idempotency_key,
        )

    async def retry_user_data_reset(
        self,
        user_id: str,
        operation_id: str,
        current_token: str,
    ) -> UserDataResetData:
        """Resume an owned incomplete reset operation forward from its persisted phase."""
        return await self.reset_orchestrator.retry_operation(
            user_id=user_id,
            operation_id=operation_id,
            keep_token_hash=hash_session_token(current_token.strip()),
        )

    def _issue_session(self, user_id: str) -> tuple[str, datetime.datetime]:
        token = secrets.token_urlsafe(32)
        expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
            hours=self.session_ttl_hours
        )
        self.repository.create_session(
            token_hash=hash_session_token(token),
            user_id=user_id,
            expires_at=expires_at,
        )
        return token, expires_at


class AuthRateLimiter:
    """Thread-safe sliding-window rate limiter for authentication endpoints."""

    def __init__(self, max_attempts: int = 15, window_seconds: int = 60) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._attempts: dict[str, deque[float]] = {}

    def check_and_record(self, key: str) -> None:
        """Record an attempt for key and raise RateLimitError if limit exceeded."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._attempts.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_attempts:
                raise RateLimitError(
                    "Too many authentication attempts. Please wait and try again."
                )
            bucket.append(now)
