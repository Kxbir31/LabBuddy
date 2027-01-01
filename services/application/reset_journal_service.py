"""Durable reset-operation journal service and centralized forward-only state machine."""

from __future__ import annotations

import re

from app.exceptions import ConflictError, ResourceNotFoundError, ValidationAppError
from database.models import (
    ResetOperationPhase,
    ResetOperationRecord,
    ResetOperationStatus,
    ResetWorkerClaim,
)
from database.repository import ReportRepository
from services.errors import (
    InvalidResetTransitionError,
    ResetOperationActiveError,
    ResetOperationNotFoundError,
    StaleResetClaimDomainError,
)

IDEMPOTENCY_KEY_MAX_LENGTH = 128
_FAILURE_CODE_PATTERN = re.compile(r"^[A-Z0-9_]{1,64}$")

_PHASE_ORDER: dict[ResetOperationPhase, int] = {
    ResetOperationPhase.REQUESTED: 0,
    ResetOperationPhase.CHAT_DELETE: 1,
    ResetOperationPhase.CLINICAL_DELETE: 2,
    ResetOperationPhase.FINALIZATION: 3,
    ResetOperationPhase.COMPLETED: 4,
}

_STATUS_TO_PHASE: dict[ResetOperationStatus, ResetOperationPhase] = {
    ResetOperationStatus.REQUESTED: ResetOperationPhase.REQUESTED,
    ResetOperationStatus.CHAT_DELETE_PENDING: ResetOperationPhase.CHAT_DELETE,
    ResetOperationStatus.CLINICAL_DELETE_PENDING: ResetOperationPhase.CLINICAL_DELETE,
    ResetOperationStatus.FINALIZATION_PENDING: ResetOperationPhase.FINALIZATION,
    ResetOperationStatus.COMPLETED: ResetOperationPhase.COMPLETED,
}

ALLOWED_RESET_TRANSITIONS: dict[
    ResetOperationStatus, frozenset[ResetOperationStatus]
] = {
    ResetOperationStatus.REQUESTED: frozenset(
        {
            ResetOperationStatus.CHAT_DELETE_PENDING,
            ResetOperationStatus.RECOVERY_REQUIRED,
        }
    ),
    ResetOperationStatus.CHAT_DELETE_PENDING: frozenset(
        {
            ResetOperationStatus.CLINICAL_DELETE_PENDING,
            ResetOperationStatus.RECOVERY_REQUIRED,
        }
    ),
    ResetOperationStatus.CLINICAL_DELETE_PENDING: frozenset(
        {
            ResetOperationStatus.FINALIZATION_PENDING,
            ResetOperationStatus.COMPLETED,
            ResetOperationStatus.RECOVERY_REQUIRED,
        }
    ),
    ResetOperationStatus.FINALIZATION_PENDING: frozenset(
        {
            ResetOperationStatus.COMPLETED,
            ResetOperationStatus.RECOVERY_REQUIRED,
        }
    ),
    ResetOperationStatus.RECOVERY_REQUIRED: frozenset(
        {
            ResetOperationStatus.CHAT_DELETE_PENDING,
            ResetOperationStatus.CLINICAL_DELETE_PENDING,
            ResetOperationStatus.FINALIZATION_PENDING,
            ResetOperationStatus.COMPLETED,
        }
    ),
    ResetOperationStatus.COMPLETED: frozenset(),
}

_ALLOWED_RECOVERY_TARGETS: dict[
    ResetOperationPhase, frozenset[ResetOperationStatus]
] = {
    ResetOperationPhase.REQUESTED: frozenset(
        {ResetOperationStatus.CHAT_DELETE_PENDING}
    ),
    ResetOperationPhase.CHAT_DELETE: frozenset(
        {
            ResetOperationStatus.CHAT_DELETE_PENDING,
            ResetOperationStatus.CLINICAL_DELETE_PENDING,
        }
    ),
    ResetOperationPhase.CLINICAL_DELETE: frozenset(
        {
            ResetOperationStatus.CLINICAL_DELETE_PENDING,
            ResetOperationStatus.FINALIZATION_PENDING,
            ResetOperationStatus.COMPLETED,
        }
    ),
    ResetOperationPhase.FINALIZATION: frozenset(
        {
            ResetOperationStatus.FINALIZATION_PENDING,
            ResetOperationStatus.COMPLETED,
        }
    ),
    ResetOperationPhase.COMPLETED: frozenset(),
}


def sanitize_failure_code(failure_code: str) -> str:
    """Validate that last_failure_code is a stable uppercase error category token."""
    cleaned = failure_code.strip()
    if not _FAILURE_CODE_PATTERN.match(cleaned):
        raise ValidationAppError(
            "Reset failure code must be an uppercase stable token (A-Z, 0-9, _)."
        )
    return cleaned


def validate_reset_transition(
    current: ResetOperationRecord, target_status: ResetOperationStatus
) -> ResetOperationPhase:
    """Validate a state transition and return the resulting persisted phase.

    - Repeated same-state transitions are idempotent and preserve phase.
    - TERMINAL COMPLETED can never transition back to any active or recovery state.
    - RECOVERY_REQUIRED preserves the last entered phase.
    - Recovery moves strictly forward from the recorded phase (never backward).
    """
    if target_status == current.status:
        return current.phase

    allowed = ALLOWED_RESET_TRANSITIONS[current.status]
    if target_status not in allowed:
        raise InvalidResetTransitionError(
            f"Cannot transition reset operation from '{current.status.value}' to '{target_status.value}'."
        )

    if target_status == ResetOperationStatus.RECOVERY_REQUIRED:
        return current.phase

    if current.status == ResetOperationStatus.RECOVERY_REQUIRED:
        allowed_recovery = _ALLOWED_RECOVERY_TARGETS[current.phase]
        if target_status not in allowed_recovery:
            raise InvalidResetTransitionError(
                f"Cannot recover reset operation from phase '{current.phase.value}' to '{target_status.value}'."
            )

    next_phase = _STATUS_TO_PHASE[target_status]
    if _PHASE_ORDER[next_phase] < _PHASE_ORDER[current.phase]:
        raise InvalidResetTransitionError(
            f"Cannot move reset phase backward from '{current.phase.value}' to '{next_phase.value}'."
        )
    return next_phase


class ResetJournalService:
    """User-scoped application service managing durable reset-operation journal entries."""

    def __init__(self, repository: ReportRepository) -> None:
        self.repository = repository

    def create_or_get_operation(
        self, user_id: str, idempotency_key: str
    ) -> tuple[ResetOperationRecord, bool]:
        """Create a new REQUESTED reset record or return the existing one for idempotency_key."""
        cleaned_key = idempotency_key.strip()
        if not cleaned_key or len(cleaned_key) > IDEMPOTENCY_KEY_MAX_LENGTH:
            raise ValidationAppError(
                f"idempotency_key must be between 1 and {IDEMPOTENCY_KEY_MAX_LENGTH} characters."
            )
        try:
            return self.repository.create_or_get_reset_operation(
                user_id=user_id,
                idempotency_key=cleaned_key,
            )
        except ResetOperationActiveError as exc:
            raise ConflictError(
                "An active reset operation already exists for this account.",
                error_code="RESET_OPERATION_ACTIVE",
            ) from exc

    def get_operation(
        self, user_id: str, operation_id: str
    ) -> ResetOperationRecord:
        """Return an owned reset operation record or raise 404."""
        record = self.repository.get_reset_operation(
            user_id=user_id, operation_id=operation_id
        )
        if record is None:
            raise ResourceNotFoundError(f"Reset operation '{operation_id}' not found.")
        return record

    def get_active_operation(self, user_id: str) -> ResetOperationRecord | None:
        """Return the caller's active (non-completed) reset operation, if any."""
        return self.repository.get_active_reset_operation(user_id=user_id)

    def transition_operation(
        self,
        user_id: str,
        operation_id: str,
        target_status: ResetOperationStatus,
        *,
        claim: ResetWorkerClaim | None = None,
    ) -> ResetOperationRecord:
        """Validate and persist a forward state transition for an owned reset operation."""
        try:
            return self.repository.transition_reset_operation(
                user_id=user_id,
                operation_id=operation_id,
                target_status=target_status,
                transition_validator=validate_reset_transition,
                claim=claim,
            )
        except ResetOperationNotFoundError as exc:
            raise ResourceNotFoundError(
                f"Reset operation '{operation_id}' not found."
            ) from exc
        except InvalidResetTransitionError as exc:
            raise ConflictError(
                str(exc),
                error_code="INVALID_RESET_TRANSITION",
            ) from exc

    def record_failure(
        self,
        user_id: str,
        operation_id: str,
        failure_code: str,
        *,
        claim: ResetWorkerClaim | None = None,
    ) -> ResetOperationRecord:
        """Mark an owned active reset operation as RECOVERY_REQUIRED with a sanitized code."""
        safe_code = sanitize_failure_code(failure_code)
        try:
            return self.repository.transition_reset_operation(
                user_id=user_id,
                operation_id=operation_id,
                target_status=ResetOperationStatus.RECOVERY_REQUIRED,
                transition_validator=validate_reset_transition,
                increment_attempt=True,
                failure_code=safe_code,
                claim=claim,
            )
        except ResetOperationNotFoundError as exc:
            raise ResourceNotFoundError(
                f"Reset operation '{operation_id}' not found."
            ) from exc
        except InvalidResetTransitionError as exc:
            raise ConflictError(
                str(exc),
                error_code="INVALID_RESET_TRANSITION",
            ) from exc
