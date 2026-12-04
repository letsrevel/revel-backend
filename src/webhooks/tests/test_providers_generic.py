"""Tests for the generic signed webhook provider: signing, URL rules, window, retries, flag gates, secrecy."""

import base64
import hashlib
import hmac
import json
import typing as t
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.test import override_settings
from freezegun import freeze_time

from common.safe_http import SafeHTTPError
from events.models import Organization
from webhooks import catalog
from webhooks.models import Delivery, Destination, OutboundEvent
from webhooks.providers.generic import GenericProvider, new_secret, sign
from webhooks.providers.registry import get_provider
from webhooks.service import org_destinations
from webhooks.service.delivery import drain_destination
from webhooks.service.delivery_outcome import GENERIC_RETRY_SCHEDULE, retry_schedule
from webhooks.service.fanout import fan_out
from webhooks.service.test_send import send_test
from webhooks.tests.helpers import make_delivery, response
from webhooks.types import Envelope, InvalidCredentialsError, Outcome, OutgoingRequest, RenderedItem

pytestmark = pytest.mark.django_db

URL = "https://hooks.example.com/in/abc?token=routing-token-xyz"
T0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
provider = GenericProvider()

# A known-answer vector. The key is bytes 0..31, so the expected value is fixed and independent of the code.
KAT_KEY = bytes(range(32))
KAT_SECRET = "whsec_" + base64.b64encode(KAT_KEY).decode()
KAT_ID = "msg_p9Nf2xK"
KAT_TS = "1700000000"
KAT_BODY = b'{"a":1}'
KAT_SIGNATURE = "v1,lQ8MXJx+SQy5W2smGb5f0qPB8uKC+kn/sH+jiLy0rEw="


@pytest.fixture(autouse=True)
def _generic_enabled(settings: t.Any) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = True
    settings.WEBHOOKS_ORG_ENABLED = True


def _reference_signature(secret: str, msg_id: str, timestamp: str, body: bytes) -> str:
    """The documented algorithm, written again with the standard library only."""
    key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    mac = hmac.new(key, f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


def _verify(headers: t.Mapping[str, str], body: bytes, secret: str) -> bool:
    """A receiver: accept when any signature in the header matches the one computed from ``secret``."""
    expected = _reference_signature(secret, headers["webhook-id"], headers["webhook-timestamp"], body)
    return any(hmac.compare_digest(candidate, expected) for candidate in headers["webhook-signature"].split(" "))


def _envelope(message: str = "hello") -> Envelope:
    return {
        "id": str(uuid.uuid4()),
        "type": "test.ping",
        "schema_version": 1,
        "created_at": "2026-12-04T12:00:00+00:00",
        "livemode": False,
        "organization": None,
        "data": {"message": message},
    }


def _item(envelope: Envelope | None = None) -> RenderedItem:
    envelope = envelope or _envelope()
    return RenderedItem(title=envelope["type"], description="", envelope=envelope)


def _creds(**extra: t.Any) -> dict[str, t.Any]:
    return {"url": URL, "secret": new_secret(), "previous_secret": None, "previous_valid_until": None, **extra}


def _build(creds: dict[str, t.Any], delivery_id: uuid.UUID | None = None) -> OutgoingRequest:
    (request,) = provider.build_requests(creds, [(delivery_id or uuid.uuid4(), _item())])
    return request


# --- signing -------------------------------------------------------------------------------------------------


def test_registered() -> None:
    assert isinstance(get_provider("generic"), GenericProvider)
    assert provider.max_items_per_claim == 1


def test_known_answer_vector() -> None:
    """The signature of a fixed key, id, timestamp and body equals the precomputed value."""
    assert sign(KAT_SECRET, KAT_ID, KAT_TS, KAT_BODY) == KAT_SIGNATURE
    assert _reference_signature(KAT_SECRET, KAT_ID, KAT_TS, KAT_BODY) == KAT_SIGNATURE


def test_new_secret_shape() -> None:
    secret = new_secret()
    assert secret.startswith("whsec_")
    assert len(base64.b64decode(secret[6:], validate=True)) == 32
    assert secret != new_secret()


@freeze_time(T0)
def test_request_verifies_with_an_independent_receiver() -> None:
    creds = _creds()
    delivery_id = uuid.uuid4()

    request = _build(creds, delivery_id)

    assert request.headers["webhook-id"] == f"msg_{delivery_id.hex}"
    assert request.headers["webhook-timestamp"] == str(int(T0.timestamp()))
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["User-Agent"] == "Revel-Webhooks/1"
    assert _verify(request.headers, request.body, creds["secret"])
    assert not _verify(request.headers, request.body + b" ", creds["secret"])
    assert not _verify(request.headers, request.body, new_secret())
    assert request.allowed_hosts is None
    assert request.path_pattern is None
    assert request.url == URL
    assert request.delivery_ids == (delivery_id,)


def test_body_is_compact_sorted_json() -> None:
    envelope = _envelope("a b")
    (request,) = provider.build_requests(_creds(), [(uuid.uuid4(), _item(envelope))])
    assert request.body == json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode()
    assert request.body.startswith(b'{"created_at":')


def test_nan_in_the_envelope_is_refused() -> None:
    envelope = _envelope()
    envelope["data"] = {"x": float("nan")}
    with pytest.raises(ValueError):
        provider.build_requests(_creds(), [(uuid.uuid4(), _item(envelope))])


def test_item_without_envelope_is_refused() -> None:
    with pytest.raises(InvalidCredentialsError):
        provider.build_requests(_creds(), [(uuid.uuid4(), RenderedItem(title="t", description="d"))])


def test_id_is_stable_and_timestamp_fresh_across_attempts() -> None:
    delivery_id = uuid.uuid4()
    creds = _creds()
    with freeze_time(T0) as clock:
        first = _build(creds, delivery_id)
        clock.tick(timedelta(minutes=2))
        second = _build(creds, delivery_id)
    assert first.headers["webhook-id"] == second.headers["webhook-id"]
    assert int(second.headers["webhook-timestamp"]) - int(first.headers["webhook-timestamp"]) == 120
    assert first.headers["webhook-signature"] != second.headers["webhook-signature"]
    assert _verify(second.headers, second.body, creds["secret"])


# --- rotation window -----------------------------------------------------------------------------------------


def _rotated(until: str | None, *, old: str | None = None) -> tuple[dict[str, t.Any], str]:
    old = old or new_secret()
    return _creds(previous_secret=old, previous_valid_until=until), old


def test_previous_secret_signs_inside_the_window() -> None:
    creds, old = _rotated((T0 + timedelta(hours=1)).isoformat())
    with freeze_time(T0):
        request = _build(creds)
    assert len(request.headers["webhook-signature"].split(" ")) == 2
    assert request.headers["webhook-signature"].startswith("v1,")
    assert _verify(request.headers, request.body, creds["secret"])
    assert _verify(request.headers, request.body, old)


def test_previous_secret_stops_at_the_boundary() -> None:
    until = T0 + timedelta(hours=1)
    creds, old = _rotated(until.isoformat())
    with freeze_time(until - timedelta(seconds=1)):
        assert _verify((inside := _build(creds)).headers, inside.body, old)
    for moment in (until, until + timedelta(seconds=1)):
        with freeze_time(moment):
            request = _build(creds)
        assert len(request.headers["webhook-signature"].split(" ")) == 1
        assert not _verify(request.headers, request.body, old)
        assert _verify(request.headers, request.body, creds["secret"])


@pytest.mark.parametrize("until", [None, "garbage", "2026-12-05T12:00:00", "", 12345])
def test_unreadable_window_gives_no_old_signature(until: object) -> None:
    """Missing, unparsable or naive end time: fail closed."""
    creds, old = _rotated(t.cast(str | None, until))
    with freeze_time(T0):
        request = _build(creds)
    assert len(request.headers["webhook-signature"].split(" ")) == 1
    assert not _verify(request.headers, request.body, old)


def test_malformed_previous_secret_is_ignored_when_signing() -> None:
    creds = _creds(previous_secret="whsec_nope", previous_valid_until=(T0 + timedelta(hours=1)).isoformat())
    with freeze_time(T0):
        request = _build(creds)
    assert len(request.headers["webhook-signature"].split(" ")) == 1


# --- URL rules and credentials -------------------------------------------------------------------------------


def test_validate_accepts_a_query_and_keeps_server_keys() -> None:
    creds = _creds()
    assert provider.validate_credentials(creds) == creds
    assert provider.validate_credentials({**creds, "url": "https://example.com:443/x"})["url"]
    assert provider.target_hint(creds) == "hooks.example.com"
    assert "routing-token" not in provider.target_hint(creds)
    assert len(provider.target_hint({"url": "https://" + "a" * 200 + ".com/x"})) == 64


@pytest.mark.parametrize(
    "url",
    [
        None,
        123,
        "",
        "http://example.com/x",
        "https://example.com:8443/x",
        "https://user:pw@example.com/x",
        "https://example.com/x#frag",
        "https://example.com/ x",
        "https://example.com/x\n",
        "https:///path",
        "https://example.com/" + "a" * 2048,
        "ftp://example.com/x",
    ],
)
def test_validate_rejects_urls_without_leaking(url: object) -> None:
    with pytest.raises(InvalidCredentialsError) as exc:
        provider.validate_credentials(_creds(url=url))
    assert "example.com" not in str(exc.value)
    assert str(exc.value).startswith("Invalid generic credentials: ")
    with pytest.raises(InvalidCredentialsError):
        _build(_creds(url=url))  # The send-time check runs the same rules.


@pytest.mark.parametrize(
    "secret",
    [
        None,
        "",
        "whsec_",
        "abc",
        "whsec_" + "A" * 10,
        "whsec_" + base64.urlsafe_b64encode(b"\xfb" * 32).decode(),
        "whsec_" + base64.b64encode(b"x" * 31).decode(),
        "whsec_" + base64.b64encode(b"x" * 33).decode(),
        5,
    ],
)
def test_validate_rejects_bad_secrets_without_leaking(secret: object) -> None:
    with pytest.raises(InvalidCredentialsError) as exc:
        provider.validate_credentials(_creds(secret=secret))
    assert "whsec_" not in str(exc.value)


def test_validate_requires_the_pair_and_a_valid_window() -> None:
    with pytest.raises(InvalidCredentialsError):
        provider.validate_credentials(_creds(previous_secret=new_secret()))
    with pytest.raises(InvalidCredentialsError):
        provider.validate_credentials(_creds(previous_valid_until=T0.isoformat()))
    with pytest.raises(InvalidCredentialsError):
        provider.validate_credentials(_creds(previous_secret=new_secret(), previous_valid_until="2026-12-05T12:00:00"))
    with pytest.raises(InvalidCredentialsError):
        provider.validate_credentials(_creds(previous_secret="whsec_bad", previous_valid_until=T0.isoformat()))


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (200, Outcome.SUCCESS),
        (204, Outcome.SUCCESS),
        (299, Outcome.SUCCESS),
        (429, Outcome.RATE_LIMITED),
        (410, Outcome.GONE),
        (400, Outcome.RETRY),
        (401, Outcome.RETRY),
        (404, Outcome.RETRY),
        (413, Outcome.RETRY),
        (500, Outcome.RETRY),
        (503, Outcome.RETRY),
    ],
)
def test_classify(status: int, outcome: Outcome) -> None:
    assert provider.classify(status, httpx.Headers(), b"ignored body").outcome is outcome


def test_classify_reads_retry_after_and_never_the_body() -> None:
    classified = provider.classify(429, httpx.Headers({"Retry-After": "42"}), b"\xff\xfe not json")
    assert (classified.outcome, classified.retry_after) == (Outcome.RATE_LIMITED, 42.0)


def test_reprs_hold_neither_secret_nor_signature_nor_envelope() -> None:
    creds = _creds()
    request = _build(creds)
    text = repr(request) + repr(_item())
    assert creds["secret"] not in text
    assert request.headers["webhook-signature"] not in text
    assert "hello" not in text
    assert URL not in text


# --- catalog render ------------------------------------------------------------------------------------------


@pytest.fixture
def org_destination(organization: Organization) -> Destination:
    return _generic_destination(organization)


def _generic_destination(organization: Organization | None, **kwargs: t.Any) -> Destination:
    fields: dict[str, t.Any] = {
        "scope": Destination.Scope.ORGANIZATION,
        "organization": organization,
        "provider": Destination.Provider.GENERIC,
        "name": "g",
        "event_types": ["test.ping"],
    }
    fields.update(kwargs)
    destination = Destination(**fields)
    destination.set_credentials(_creds())
    destination.save()
    return destination


def test_render_carries_the_envelope(org_destination: Destination) -> None:
    event = OutboundEvent.objects.create(type="test.ping", payload={"message": "m"}, dedup_key="r1")
    item = catalog.render(event, org_destination)
    assert item.envelope is not None
    assert (item.title, item.description) == ("test.ping", "")
    assert item.envelope["data"] == {"message": "m"}
    assert item.envelope["id"] == str(event.id)


# --- delivery engine -----------------------------------------------------------------------------------------


@pytest.fixture
def send() -> Iterator[MagicMock]:
    with patch("webhooks.service.delivery.safe_request", return_value=response(204)) as mock:
        yield mock


def test_delivered_request_verifies_and_leaves_no_secret_behind(send: MagicMock, org_destination: Destination) -> None:
    secret = org_destination.get_credentials()["secret"]
    delivery = make_delivery(org_destination)

    assert drain_destination(org_destination.id)[0] == 1

    (call,) = send.call_args_list
    assert call.kwargs["allow_private"] is False
    assert call.kwargs["allowed_hosts"] is None
    assert call.kwargs["path_pattern"] is None
    assert call.args[1] == URL
    assert call.kwargs["headers"]["webhook-id"] == f"msg_{delivery.id.hex}"
    assert _verify(call.kwargs["headers"], call.kwargs["content"], secret)
    delivery.refresh_from_db()
    assert delivery.status == "succeeded"
    stored = " ".join(str(v) for v in Delivery.objects.filter(pk=delivery.pk).values()) + " ".join(
        str(row.__dict__) for row in Destination.history.filter(id=org_destination.id)
    )
    assert secret not in stored
    assert "routing-token" not in stored


def test_retries_follow_the_generic_schedule_then_fail(send: MagicMock, org_destination: Destination) -> None:
    """Seven back-offs (30 s to 12 h), then the 8th failed attempt fails the delivery."""
    send.return_value = response(500)
    assert [s.total_seconds() for s in GENERIC_RETRY_SCHEDULE] == [30, 120, 600, 3600, 10800, 21600, 43200]
    assert retry_schedule("generic") is GENERIC_RETRY_SCHEDULE
    assert len(retry_schedule("discord")) == 5
    with freeze_time(T0) as clock:
        delivery = make_delivery(org_destination)
        now = T0
        for attempt in range(1, 8):
            drain_destination(org_destination.id)
            delivery.refresh_from_db()
            assert (delivery.status, delivery.attempts) == ("pending", attempt)
            assert delivery.next_attempt_at == now + GENERIC_RETRY_SCHEDULE[attempt - 1]
            assert delivery.error_class == "http_500"
            now = delivery.next_attempt_at
            clock.move_to(now)
        drain_destination(org_destination.id)
    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == ("failed", 8)
    ids = {call.kwargs["headers"]["webhook-id"] for call in send.call_args_list}
    assert ids == {f"msg_{delivery.id.hex}"}  # One id for all eight attempts.
    stamps = [call.kwargs["headers"]["webhook-timestamp"] for call in send.call_args_list]
    assert len(set(stamps)) == 8  # Each attempt has its own timestamp.


def test_410_disables_the_destination(send: MagicMock, org_destination: Destination) -> None:
    send.return_value = response(410)
    delivery = make_delivery(org_destination)
    drain_destination(org_destination.id)
    delivery.refresh_from_db()
    org_destination.refresh_from_db()
    assert (delivery.status, org_destination.enabled) == ("failed", False)


def test_credentials_are_read_fresh_for_each_batch(send: MagicMock, org_destination: Destination) -> None:
    """A rotation that commits during the first send signs the second delivery with the new secret."""
    old_secret = org_destination.get_credentials()["secret"]
    make_delivery(org_destination, message="one")
    make_delivery(org_destination, message="two")
    rotated: list[str] = []

    def rotate_during_first(*args: t.Any, **kwargs: t.Any) -> t.Any:
        if not rotated:
            rotated.append(org_destinations.rotate_secret(Destination.objects.get(pk=org_destination.pk), None))
        return response(204)

    send.side_effect = rotate_during_first

    assert drain_destination(org_destination.id)[0] == 2

    first, second = (call.kwargs for call in send.call_args_list)
    assert _verify(first["headers"], first["content"], old_secret)
    assert _verify(second["headers"], second["content"], rotated[0])
    assert _verify(second["headers"], second["content"], old_secret)  # Still inside the 24 h window.


def test_url_is_checked_again_at_send_time(send: MagicMock, org_destination: Destination) -> None:
    creds = org_destination.get_credentials()
    org_destination.set_credentials({**creds, "url": "http://example.com/plain"})
    org_destination.save()
    delivery = make_delivery(org_destination)

    drain_destination(org_destination.id)

    delivery.refresh_from_db()
    assert (delivery.status, delivery.error_class) == ("failed", "InvalidCredentialsError")
    send.assert_not_called()


def test_private_target_is_refused_at_send_time(organization: Organization) -> None:
    """The real safe client refuses a loopback address, with the private-target setting on or off."""
    destination = _generic_destination(organization)
    creds = destination.get_credentials()
    destination.set_credentials({**creds, "url": "https://127.0.0.1/hook"})
    destination.save()
    delivery = make_delivery(destination)

    with override_settings(WEBHOOKS_ALLOW_PRIVATE_TARGETS=True):
        drain_destination(destination.id)

    delivery.refresh_from_db()
    assert (delivery.status, delivery.error_class) == ("failed", "BlockedTargetError")


def test_allow_private_is_false_even_for_an_operator_scope_generic(send: MagicMock) -> None:
    destination = _generic_destination(None, scope=Destination.Scope.OPERATOR)
    make_delivery(destination)
    with override_settings(WEBHOOKS_ALLOW_PRIVATE_TARGETS=True):
        drain_destination(destination.id)
    assert send.call_args.kwargs["allow_private"] is False


# --- flag off ------------------------------------------------------------------------------------------------


def test_flag_off_rows_wait_and_nothing_is_sent(send: MagicMock, org_destination: Destination, settings: t.Any) -> None:
    delivery = make_delivery(org_destination)
    settings.WEBHOOKS_GENERIC_ENABLED = False

    assert drain_destination(org_destination.id) == (0, False)

    send.assert_not_called()
    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == ("pending", 0)
    settings.WEBHOOKS_GENERIC_ENABLED = True
    assert drain_destination(org_destination.id)[0] == 1  # The row was waiting.


def test_flag_off_fan_out_skips_generic(
    organization: Organization, org_destination: Destination, settings: t.Any
) -> None:
    other = _generic_destination(organization, name="g2", provider=Destination.Provider.DISCORD)
    event = OutboundEvent.objects.create(type="test.ping", organization=organization, payload={}, dedup_key="f1")
    settings.WEBHOOKS_GENERIC_ENABLED = False

    assert fan_out(event.id) == [other.id]
    assert not Delivery.objects.filter(destination=org_destination).exists()

    settings.WEBHOOKS_GENERIC_ENABLED = True
    event2 = OutboundEvent.objects.create(type="test.ping", organization=organization, payload={}, dedup_key="f2")
    assert org_destination.id in fan_out(event2.id)


def test_flag_off_relay_does_not_return_a_generic_destination(org_destination: Destination, settings: t.Any) -> None:
    from webhooks.service.relay import due_destination_ids

    make_delivery(org_destination)
    now = datetime.now(UTC) + timedelta(minutes=1)
    settings.WEBHOOKS_GENERIC_ENABLED = False
    assert org_destination.id not in due_destination_ids(now)

    settings.WEBHOOKS_GENERIC_ENABLED = True
    assert org_destination.id in due_destination_ids(now)


def test_flag_off_summary_is_not_dispatched_to_a_generic_destination(
    organization: Organization, settings: t.Any
) -> None:
    from webhooks.service.summaries import dispatch_due_summaries

    destination = _generic_destination(
        organization, summary_cadence=Destination.SummaryCadence.DAILY, send_empty_summary=True, event_types=[]
    )
    Destination.objects.filter(pk=destination.pk).update(created_at=datetime(2026, 1, 1, tzinfo=UTC))
    now = datetime(2026, 3, 11, 9, 0, tzinfo=UTC)

    settings.WEBHOOKS_GENERIC_ENABLED = False
    assert dispatch_due_summaries(now) == 0
    assert not OutboundEvent.objects.filter(type="organization.summary").exists()

    settings.WEBHOOKS_GENERIC_ENABLED = True
    with patch("webhooks.tasks.drain.delay"):
        assert dispatch_due_summaries(now) == 1


def test_flag_off_test_send_is_refused(org_destination: Destination, settings: t.Any) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = False
    with patch("webhooks.service.test_send.safe_request") as request:
        result = send_test(org_destination)
    assert (result.ok, result.error_class) == (False, "ProviderDisabled")
    request.assert_not_called()


def test_test_send_signs_and_never_private(org_destination: Destination) -> None:
    secret = org_destination.get_credentials()["secret"]
    with patch("webhooks.service.test_send.safe_request", return_value=response(200)) as request:
        result = send_test(org_destination)
    assert result.ok
    kwargs = request.call_args.kwargs
    assert kwargs["allow_private"] is False
    assert _verify(kwargs["headers"], kwargs["content"], secret)
    assert kwargs["headers"]["webhook-id"].startswith("msg_")


def test_test_send_envelope_names_the_organization(org_destination: Destination) -> None:
    with patch("webhooks.service.test_send.safe_request", return_value=response(200)) as request:
        assert send_test(org_destination).ok
    envelope = json.loads(request.call_args.kwargs["content"])
    assert envelope["organization"] == {
        "id": str(org_destination.organization_id),
        "slug": org_destination.organization.slug,  # type: ignore[union-attr]
        "name": org_destination.organization.name,  # type: ignore[union-attr]
    }


def test_test_send_error_class_only(org_destination: Destination) -> None:
    with patch("webhooks.service.test_send.safe_request", side_effect=SafeHTTPError("https://x/secret")):
        result = send_test(org_destination)
    assert (result.ok, result.error_class) == (False, "SafeHTTPError")
