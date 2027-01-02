"""The unhandled-exception log masks credential query params, not only ``token`` (#1042)."""

import json

from django.test import RequestFactory
from structlog.testing import capture_logs

from api.exception_handlers import handle_general_exception, obfuscate


def test_credential_query_params_are_masked() -> None:
    data = {"token": "t", "sig": "s", "code": "c", "ot": "o", "et": "e", "page": "2", "state": "st"}

    masked = obfuscate(data)

    assert {k: masked[k] for k in ("token", "sig", "code", "ot", "et")} == dict.fromkeys(
        ("token", "sig", "code", "ot", "et"), "********"
    )
    assert masked["page"] == "2"
    assert masked["state"] == "********"  # the OAuth state is a credential, as in the traces
    assert data["sig"] == "s"  # input untouched


def test_jwt_body_fields_are_masked() -> None:
    """Refresh/access token fields in a logged request body are masked."""
    data = {"refresh": "r", "refresh_token": "rt", "access": "a", "access_token": "at", "page": "2"}

    masked = obfuscate(data)

    assert all(masked[k] == "********" for k in ("refresh", "refresh_token", "access", "access_token"))
    assert masked["page"] == "2"


def test_the_other_person_of_a_ticket_is_masked_in_a_nested_body() -> None:
    """The checkout body holds the persons inside its lists (#2072)."""
    person = {"name": "Ada Person", "email": "ada.person@example.org"}
    data = {"groups": [{"tier_id": "x", "tickets": [{"guest_name": None}, {"day_member": person}]}], "page": 2}

    masked = obfuscate(data)

    assert masked == {
        "groups": [{"tier_id": "x", "tickets": [{"guest_name": "********"}, {"day_member": "********"}]}],
        "page": 2,
    }
    assert person["name"] == "Ada Person"  # input untouched


def test_the_note_and_the_pronouns_of_a_guest_are_masked() -> None:
    masked = obfuscate({"note": "I use a wheelchair.", "pronouns": "they/them", "discount_code": "X"})

    assert masked == {"note": "********", "pronouns": "********", "discount_code": "X"}


def test_the_error_log_of_a_checkout_holds_no_person(rf: RequestFactory) -> None:
    body = {"tickets": [{"day_member": {"name": "Ada Person", "email": "ada.person@example.org"}}]}
    request = rf.post("/checkout", data=json.dumps(body), content_type="application/json")

    with capture_logs() as logs:
        handle_general_exception(request, RuntimeError("boom"))

    assert logs[0]["json_payload"] == {"tickets": [{"day_member": "********"}]}
    assert "Ada" not in str(logs) and "ada.person" not in str(logs)


def test_questionnaire_answers_of_a_guest_are_masked() -> None:
    masked = obfuscate(
        {
            "first_name": "Sam",
            "last_name": "Doe",
            "submissions": [{"free_text_answers": [{"question_id": "q", "answer": "My health"}]}],
        }
    )

    assert masked == {
        "first_name": "********",
        "last_name": "********",
        "submissions": [{"free_text_answers": [{"question_id": "q", "answer": "********"}]}],
    }


def test_an_invitation_link_is_masked() -> None:
    assert obfuscate({"X-Event-Token": "secret", "event_token": "secret"}) == {
        "X-Event-Token": "********",
        "event_token": "********",
    }
