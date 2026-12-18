"""Application-level errors with user-facing (Persian) messages."""

from __future__ import annotations


class UserError(Exception):
    """Base error whose message is safe to show to end users."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ValidationError(UserError):
    """User input failed validation."""


class NotFoundError(UserError):
    """The requested entity does not exist or is not visible to the actor."""


class PermissionDeniedError(UserError):
    """The actor is not allowed to perform this action."""


class LimitExceededError(UserError):
    """The actor reached a configured limit (e.g. max active alerts)."""
