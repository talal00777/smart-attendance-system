"""Timing checks for checkpoint windows, QR tokens and accepted attempts.

Callers supply server-side metadata. Authentication, location checks and
persistence are handled by the checkpoint service.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum


QR_MAX_LIFETIME = timedelta(seconds=5)
ATTEMPT_LIFETIME = timedelta(seconds=60)


class CheckpointStage(str, Enum):
    START = "START"
    END = "END"


class TimingReason(str, Enum):
    ACCEPTABLE = "ACCEPTABLE"
    WINDOW_CLOSED = "WINDOW_CLOSED"
    WRONG_CONTEXT = "WRONG_CONTEXT"
    QR_NOT_CURRENT = "QR_NOT_CURRENT"
    REVOKED = "REVOKED"
    ATTEMPT_NOT_STARTED = "ATTEMPT_NOT_STARTED"
    ATTEMPT_EXPIRED = "ATTEMPT_EXPIRED"
    CANCELLED = "CANCELLED"


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("A timezone-aware server timestamp is required.")
    return value.astimezone(timezone.utc)


def _identifier(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A nonempty server-side identifier is required.")


@dataclass(frozen=True)
class CheckpointWindow:
    """One professor-controlled window; reopening must use a new window_id."""

    session_id: str
    window_id: str
    stage: CheckpointStage
    opens_at: datetime
    closes_at: datetime

    def __post_init__(self) -> None:
        _identifier(self.session_id)
        _identifier(self.window_id)
        if not isinstance(self.stage, CheckpointStage):
            raise ValueError("stage must be a CheckpointStage.")
        object.__setattr__(self, "opens_at", _utc(self.opens_at))
        object.__setattr__(self, "closes_at", _utc(self.closes_at))
        if self.closes_at <= self.opens_at:
            raise ValueError("Checkpoint duration must be positive.")

    def accepts_at(self, now: datetime) -> bool:
        return self.opens_at <= _utc(now) < self.closes_at


@dataclass(frozen=True)
class QrValidity:
    """Temporal metadata loaded only after QR integrity has been verified."""

    session_id: str
    window_id: str
    stage: CheckpointStage
    issued_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        _identifier(self.session_id)
        _identifier(self.window_id)
        if not isinstance(self.stage, CheckpointStage):
            raise ValueError("stage must be a CheckpointStage.")
        object.__setattr__(self, "issued_at", _utc(self.issued_at))
        object.__setattr__(self, "expires_at", _utc(self.expires_at))
        if not timedelta(0) < self.expires_at - self.issued_at <= QR_MAX_LIFETIME:
            raise ValueError("QR lifetime must be positive and at most five seconds.")

    @classmethod
    def for_window(cls, window: CheckpointWindow, issued_at: datetime) -> QrValidity:
        """Build validity metadata, not a token; clamp expiry to window close."""
        issued_at = _utc(issued_at)
        if not window.accepts_at(issued_at):
            raise ValueError("Cannot issue QR validity outside an open checkpoint.")
        return cls(
            session_id=window.session_id,
            window_id=window.window_id,
            stage=window.stage,
            issued_at=issued_at,
            expires_at=min(issued_at + QR_MAX_LIFETIME, window.closes_at),
        )


def check_redemption_timing(
    window: CheckpointWindow,
    qr: QrValidity,
    now: datetime,
    *,
    revoked: bool = False,
) -> TimingReason:
    """Check temporal context only; ACCEPTABLE is not an attendance decision."""
    now = _utc(now)
    if revoked:
        return TimingReason.REVOKED
    if (qr.session_id, qr.window_id, qr.stage) != (window.session_id, window.window_id, window.stage):
        return TimingReason.WRONG_CONTEXT
    if not window.accepts_at(now):
        return TimingReason.WINDOW_CLOSED
    if not (window.opens_at <= qr.issued_at <= now < qr.expires_at):
        return TimingReason.QR_NOT_CURRENT
    return TimingReason.ACCEPTABLE


@dataclass(frozen=True)
class AcceptedAttemptTiming:
    """Completion timing based on the original server acceptance time.

    Load accepted_at from the saved attempt, including on retries. QR expiry
    and normal window closure do not change this deadline.
    """

    accepted_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "accepted_at", _utc(self.accepted_at))

    @property
    def deadline(self) -> datetime:
        return self.accepted_at + ATTEMPT_LIFETIME

    def check_completion(self, now: datetime, *, cancelled: bool = False) -> TimingReason:
        """Check cancellation and deadline again before committing completion."""
        now = _utc(now)
        if cancelled:
            return TimingReason.CANCELLED
        if now < self.accepted_at:
            return TimingReason.ATTEMPT_NOT_STARTED
        if now >= self.deadline:
            return TimingReason.ATTEMPT_EXPIRED
        return TimingReason.ACCEPTABLE
