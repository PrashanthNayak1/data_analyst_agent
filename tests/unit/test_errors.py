"""The error hierarchy separates safe public messages from internal details."""

from __future__ import annotations

import pytest

from insight_engine.core.errors import (
    AuthenticationRequiredError,
    ConfigurationError,
    ConflictError,
    DataQualityError,
    InsightError,
    NotFoundError,
    PermissionDeniedError,
    ProviderError,
    QueryRejectedError,
    ValidationFailedError,
)

ALL_ERRORS: list[type[InsightError]] = [
    ConfigurationError,
    ValidationFailedError,
    AuthenticationRequiredError,
    NotFoundError,
    PermissionDeniedError,
    ConflictError,
    QueryRejectedError,
    DataQualityError,
    ProviderError,
]


@pytest.mark.parametrize("error_cls", ALL_ERRORS)
def test_every_error_is_an_insight_error_with_a_default_message(
    error_cls: type[InsightError],
) -> None:
    error = error_cls()

    assert isinstance(error, InsightError)
    assert error.public_message == error_cls.default_message
    assert error.code != InsightError.code


def test_error_codes_are_unique() -> None:
    codes = [cls.code for cls in ALL_ERRORS]
    assert len(codes) == len(set(codes))


def test_internal_detail_is_kept_out_of_the_public_message() -> None:
    error = NotFoundError("Dataset not found.", detail="SELECT * FROM app.datasets WHERE id=42")

    assert str(error) == "Dataset not found."
    assert "SELECT" not in error.public_message
    assert error.detail is not None


def test_unmapped_error_subclass_falls_back_to_parent_status_or_500() -> None:
    from http import HTTPStatus

    from insight_engine.api.errors import status_for

    class DatasetMissingError(NotFoundError):
        code = "dataset_missing"

    class BrandNewError(InsightError):
        code = "brand_new"

    assert status_for(DatasetMissingError()) is HTTPStatus.NOT_FOUND  # inherits mapping
    assert status_for(BrandNewError()) is HTTPStatus.INTERNAL_SERVER_ERROR
