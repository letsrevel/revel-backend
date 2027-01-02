"""Error logs follow the failure log rule: codes and frames, no exception text (``common.exception_logging``)."""

import json
import typing as t

import psycopg
import pytest
from django.core.exceptions import ValidationError
from django.db import DatabaseError, OperationalError, connection, transaction
from django.test import RequestFactory
from structlog.testing import capture_logs

from api.exception_handlers import (
    handle_django_validation_error,
    handle_general_exception,
    handle_operational_error,
    obfuscate,
)

TYPED = "TYPEDVALUE"


def _database_error(sql: str) -> DatabaseError:
    """Return the real error that Postgres raises for ``sql`` on a table with three constraints."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "CREATE TEMP TABLE probe (name text CONSTRAINT probe_name_uniq UNIQUE, "
            "amount int NOT NULL CONSTRAINT probe_amount_positive CHECK (amount > 0)) ON COMMIT DROP"
        )
        try:
            with transaction.atomic():
                cursor.execute(sql)
        except DatabaseError as exc:
            return exc
    raise AssertionError("the statement did not fail")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("sql", "codes"),
    [
        (f"INSERT INTO probe VALUES ('{TYPED}', NULL)", ["sqlstate=23502", "table=probe", "column=amount"]),
        (f"INSERT INTO probe VALUES ('{TYPED}', -1)", ["sqlstate=23514", "constraint=probe_amount_positive"]),
        (
            f"INSERT INTO probe VALUES ('{TYPED}', 1), ('{TYPED}', 1)",
            ["sqlstate=23505", "constraint=probe_name_uniq"],
        ),
        (f"SELECT '{TYPED}'::integer", ["sqlstate=22P02"]),
    ],
)
def test_a_database_error_logs_codes_and_frames_only(rf: RequestFactory, sql: str, codes: list[str]) -> None:
    exc = _database_error(sql)
    assert TYPED in str(exc)  # the error does quote the value

    with capture_logs() as logs:
        handle_general_exception(rf.post("/anything"), exc)

    [log] = logs
    assert TYPED not in str(log)
    assert all(code in log["error"] for code in codes), log["error"]
    assert log["exception_type"] == type(exc).__name__
    assert "test_error_log_masks.py" in log["exception"]
    assert "exc_info" not in log


@pytest.mark.django_db
def test_another_operational_error_logs_no_text(rf: RequestFactory) -> None:
    error = OperationalError(TYPED)
    error.__cause__ = psycopg.errors.AdminShutdown(TYPED)

    with capture_logs() as logs:
        handle_operational_error(rf.post("/anything"), error)

    [log] = logs
    assert TYPED not in str(log)
    assert log["error"] == "OperationalError from AdminShutdown sqlstate=57P01"


@pytest.mark.parametrize(
    "key",
    [
        "otp", "user_key", "url", "endpoint_url", "binding", "binding_hash", "consent_ticket", "state",
        "x-guest-hold", "stripe-signature", "referer", "full_name", "preferred_name", "guest_name", "username",
        "phone_number", "telegram_username", "bio", "food_item_name", "restriction_type", "address",
        "billing_name", "billing_address", "billing_address_line1", "billing_address_line2",
        "billing_postal_code", "billing_city", "billing_subdivision", "buyer_name", "buyer_vat_id",
        "buyer_address", "buyer_address_line1", "buyer_address_line2", "buyer_postal_code", "buyer_city",
        "buyer_subdivision", "vat_id", "tax_registration_number", "search", "notes", "initial_payment_notes",
        "comment", "comments", "message", "invitation_message", "subject", "body", "reason",
        "cancellation_reason", "custom_message", "reviewer_notes",
    ],
)  # fmt: skip
def test_the_key_is_masked(key: str) -> None:
    assert obfuscate({"items": [{key: TYPED}]}) == {"items": [{key: "********"}]}


def test_published_text_and_identifiers_stay() -> None:
    data = {"name": "n", "title": "t", "description": "d", "discount_code": "X", "billing_country_code": "AT"}

    assert obfuscate(data) == data


@pytest.mark.parametrize(
    "handler",
    [
        lambda request: handle_general_exception(request, RuntimeError("boom")),
        lambda request: handle_django_validation_error(request, ValidationError("bad")),
        lambda request: handle_operational_error(request, _deadlock()),
    ],
    ids=["general", "validation", "deadlock"],
)
def test_the_handlers_log_no_path_credential(rf: RequestFactory, handler: t.Callable[[t.Any], t.Any]) -> None:
    with capture_logs() as logs:
        handler(rf.post("/api/member-register-invites/s3cret/claim"))

    assert [log["path"] for log in logs] == ["/api/member-register-invites/REDACTED/claim"]


def _deadlock() -> OperationalError:
    error = OperationalError("deadlock")
    error.__cause__ = psycopg.errors.DeadlockDetected()
    return error


def test_the_logged_body_holds_no_typed_value(rf: RequestFactory) -> None:
    body = {"guest_name": TYPED, "message": TYPED}
    request = rf.post(f"/anything?search={TYPED}", data=json.dumps(body), content_type="application/json")

    with capture_logs() as logs:
        handle_general_exception(request, RuntimeError(TYPED))

    assert TYPED not in str(logs)
