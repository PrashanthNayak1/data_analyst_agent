"""Domain exception hierarchy.

Why: every module raises errors from one family, so the API layer can translate
them into consistent HTTP responses in a single place (centralised error
handling). Errors carry a stable machine-readable ``code`` and a
``public_message`` that is safe to show users; internal details go to logs only.

This module deliberately knows nothing about HTTP. The mapping from error
class to status code lives in ``insight_engine.api.errors``.
"""

from __future__ import annotations

from typing import ClassVar


class InsightError(Exception):
    """Base class for all expected application errors."""

    code: ClassVar[str] = "internal_error"
    default_message: ClassVar[str] = "An unexpected error occurred."

    def __init__(self, public_message: str | None = None, *, detail: str | None = None) -> None:
        self.public_message = public_message or self.default_message
        # ``detail`` is for logs/debugging only and is never returned to clients.
        self.detail = detail
        super().__init__(self.public_message)


class ConfigurationError(InsightError):
    code = "configuration_error"
    default_message = "The application is misconfigured."


class ValidationFailedError(InsightError):
    code = "validation_failed"
    default_message = "The request is invalid."


class NotFoundError(InsightError):
    code = "not_found"
    default_message = "The requested resource was not found."


class AuthenticationRequiredError(InsightError):
    code = "authentication_required"
    default_message = "Authentication is required."


class PermissionDeniedError(InsightError):
    code = "permission_denied"
    default_message = "You do not have permission to perform this action."


class ConflictError(InsightError):
    code = "conflict"
    default_message = "The request conflicts with the current state of the resource."


class QueryRejectedError(InsightError):
    code = "query_rejected"
    default_message = "The query was rejected by the safety policy."


class QueryFailedError(InsightError):
    """The database could not finish an accepted query (timeout, missing table...)."""

    code = "query_failed"
    default_message = "The query could not be completed. Try again or narrow it down."


class DataQualityError(InsightError):
    code = "data_quality_error"
    default_message = "The data does not meet the quality required for this operation."


class ProviderError(InsightError):
    code = "provider_error"
    default_message = "An external service failed. Please try again later."
