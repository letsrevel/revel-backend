"""Tests for the global API exception handlers in ``api.exception_handlers``.

These exercise the last-resort ``ValidationError`` fallback and the deadlock handler directly, with a
``RequestFactory`` request. The deadlock tests need the database for the transaction state.
"""

import json

import psycopg
import pytest
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import OperationalError, transaction
from django.test import RequestFactory
from structlog.testing import capture_logs

from api.exception_handlers import handle_django_validation_error, handle_general_exception, handle_operational_error


def test_handle_django_validation_error_dict_form(rf: RequestFactory) -> None:
    """Field-keyed (``full_clean``-style) errors keep the ``{field: [...]}`` contract."""
    request = rf.post("/anything")
    exc = ValidationError({"name": ["is required", "too short"]})

    response = handle_django_validation_error(request, exc)

    assert response.status_code == 400
    assert json.loads(response.content) == {"errors": {"name": ["is required", "too short"]}}


def test_handle_django_validation_error_string_form(rf: RequestFactory) -> None:
    """A string-form ValidationError must not crash the handler (no ``error_dict``)."""
    request = rf.post("/anything")
    exc = ValidationError("something went wrong")

    response = handle_django_validation_error(request, exc)

    assert response.status_code == 400
    assert json.loads(response.content) == {"errors": {NON_FIELD_ERRORS: ["something went wrong"]}}


def test_handle_django_validation_error_list_form(rf: RequestFactory) -> None:
    """A list-form ValidationError must not crash the handler (no ``error_dict``)."""
    request = rf.post("/anything")
    exc = ValidationError(["first problem", "second problem"])

    response = handle_django_validation_error(request, exc)

    assert response.status_code == 400
    assert json.loads(response.content) == {"errors": {NON_FIELD_ERRORS: ["first problem", "second problem"]}}


@pytest.mark.parametrize(
    ("exc", "logged"),
    [
        (
            ValidationError({"name": [ValidationError("'quoted-input-value' is bad", code="invalid_choice")]}),
            {"name": ["invalid_choice"]},
        ),
        (ValidationError("'quoted-input-value' is bad", code="invalid"), {NON_FIELD_ERRORS: ["invalid"]}),
    ],
)
def test_handle_django_validation_error_logs_codes_only(
    rf: RequestFactory, exc: ValidationError, logged: dict[str, list[str]]
) -> None:
    """The response quotes the input to its sender; the log names the fields and codes (#1650)."""
    with capture_logs() as logs:
        response = handle_django_validation_error(rf.post("/anything"), exc)
    assert b"quoted-input-value" in response.content
    assert [log["errors"] for log in logs if log["event"] == "validation_error"] == [logged]


def _operational_error(cause: Exception) -> OperationalError:
    error = OperationalError(str(cause))
    error.__cause__ = cause
    return error


@pytest.mark.django_db
def test_a_deadlock_rolls_the_request_transaction_back(rf: RequestFactory) -> None:
    """Ninja handles the error inside the view, so without the mark ``ATOMIC_REQUESTS`` would commit the request's
    earlier writes and run its ``on_commit`` callbacks (#1618)."""
    with transaction.atomic():  # stands for the ATOMIC_REQUESTS block
        response = handle_operational_error(rf.post("/anything"), _operational_error(psycopg.errors.DeadlockDetected()))
        assert transaction.get_rollback() is True

    assert response.status_code == 409
    assert json.loads(response.content)["code"] == "concurrent_change"


@pytest.mark.django_db
def test_a_lock_timeout_is_a_retryable_409_too(rf: RequestFactory) -> None:
    """55P03 (``lock_timeout`` or ``NOWAIT``) is as retryable as a deadlock (#1911)."""
    with transaction.atomic():
        response = handle_operational_error(rf.post("/anything"), _operational_error(psycopg.errors.LockNotAvailable()))
        assert transaction.get_rollback() is True

    assert response.status_code == 409
    assert json.loads(response.content)["code"] == "concurrent_change"


@pytest.mark.django_db
def test_another_database_error_is_a_500_that_rolls_back(rf: RequestFactory) -> None:
    """It falls through to the general handler, which also saves nothing of the request (#1627)."""
    with transaction.atomic():
        response = handle_operational_error(rf.post("/anything"), _operational_error(psycopg.errors.AdminShutdown()))
        assert transaction.get_rollback() is True

    assert response.status_code == 500
    assert "code" not in json.loads(response.content)


@pytest.mark.django_db
def test_an_unhandled_error_rolls_the_request_transaction_back(rf: RequestFactory) -> None:
    with transaction.atomic():  # stands for the ATOMIC_REQUESTS block
        response = handle_general_exception(rf.post("/anything"), RuntimeError("boom"))
        assert transaction.get_rollback() is True

    assert response.status_code == 500


def test_an_unhandled_error_outside_a_transaction_still_answers_500(rf: RequestFactory) -> None:
    """No atomic block (no database access at all): the handler must not try to mark a rollback."""
    assert handle_general_exception(rf.post("/anything"), RuntimeError("boom")).status_code == 500
