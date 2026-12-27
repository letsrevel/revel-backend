"""What leaves the organizer's pages: export files, staff notices, webhooks, app tools and the register invite."""

import dataclasses
import json
import re
import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.http import send_mail_to_real_addresses
from api.tests.helpers.markers import Group, Markers
from api.tests.helpers.outside import Outside
from api.tests.helpers.viewers import person, staff_with, viewers
from events.models import (
    Event,
    MembershipTier,
    Organization,
    OrganizationQuestionnaire,
    Payment,
    TicketTier,
)
from events.models.organization import PermissionMap
from events.tests.access_helpers import call, cart, client_for, give_ticket, make_event, make_free_tier
from mcp_server.tests.conftest import McpClient, make_token
from notifications.models import NotificationPreference
from oauth.models import OAuthApplication
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)
from questionnaires.models import FreeTextAnswer, FreeTextQuestion, Questionnaire, QuestionnaireSubmission
from webhooks.models import Destination

pytestmark = pytest.mark.django_db

PHONE = "+436601112233"
NOTE = "Me-rsvp-note"

Capture = t.Callable[..., t.ContextManager[list[t.Any]]]


@pytest.fixture(autouse=True)
def _real_addresses() -> None:
    send_mail_to_real_addresses()


@pytest.fixture
def organization() -> Organization:
    return Organization.objects.create(
        name="Host",
        slug="host-organization",
        owner=person("owner"),
        visibility=Organization.Visibility.PUBLIC,
        accept_membership_requests=True,
    )


@pytest.fixture
def subject() -> RevelUser:
    return person(
        "me",
        first_name="Me-first",
        last_name="Me-last",
        preferred_name="Me-pref",
        bio="Me-bio",
        phone_number=PHONE,
    )


def _legal_and_private(subject: RevelUser) -> Markers:
    """The values of the profile that only the pages for members and tickets show."""
    markers = Markers()
    for name, field in (
        ("me-first", "first_name"),
        ("me-last", "last_name"),
        ("me-phone", "phone_number"),
        ("me-bio", "bio"),
    ):
        markers.add(name, Group.ME, getattr(subject, field))
        markers.confirm_stored(name, "accounts.RevelUser", field)
    return markers


def _rsvp(client: Client, event_id: t.Any, capture: Capture, note: str = "") -> None:
    with capture(execute=True):
        response = call(client, "POST", "rsvp_event", {"note": note}, event_id=event_id, answer="yes")
    assert response.status_code == 200, response.content


# --- export files --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("requester", ["staff", "owner"], ids=["v18-staff", "v18-owner"])
def test_v18_an_export_status_is_for_the_requester_only(
    organization: Organization, django_capture_on_commit_callbacks: Capture, requester: str
) -> None:
    event = make_event(organization)
    everything = tuple(PermissionMap.model_fields)
    who = viewers(organization, *everything)
    colleague = client_for(staff_with(organization, *everything))
    asked_by = who.allowed if requester == "staff" else who.owner
    with django_capture_on_commit_callbacks(execute=True):
        created = call(asked_by, "POST", "export_attendees", event_id=event.pk)
    assert created.status_code == 202, created.content
    export_id = created.json()["id"]
    url = reverse("api:get_export_status", kwargs={"export_id": export_id})

    own = asked_by.get(url)
    assert own.status_code == 200, own.content
    assert (own.json()["id"], own.json()["status"]) == (export_id, "READY")
    assert own.json()["download_url"]
    others = [colleague, who.staff, who.member, who.stranger, who.owner if requester == "staff" else who.allowed]
    for client in others:
        response = client.get(url)
        assert response.status_code == 404, response.content
        assert "download_url" not in response.content.decode()
    assert who.anonymous.get(url).status_code == 401


# --- staff notices -------------------------------------------------------------------------------------------


@dataclasses.dataclass
class Notice:
    """An action of a person, the notice type it makes, who gets it, and the text the person wrote."""

    notification_type: str
    permission: str
    written: str
    named: bool = True


_NOTICES = {
    "rsvp": Notice("rsvp_confirmation", "invite_to_event", NOTE),
    "follow": Notice("organization_followed", "manage_members", ""),
    "membership_request": Notice("membership_request_created", "manage_members", "Me-membership-message"),
    "ticket": Notice("staff_ticket_created", "manage_tickets", ""),
    "questionnaire": Notice("questionnaire_submitted", "evaluate_questionnaire", ""),
    "invitation_request": Notice("invitation_request_created", "invite_to_event", "Me-invitation-message"),
    # A contact form notice identifies the sender by the address only.
    "contact": Notice("org_contact_message_received", "edit_organization", "Me-contact-message", named=False),
}
_CONTACT_MAILBOX = "contact@example.com"


def _act(kind: str, organization: Organization, subject: RevelUser, capture: Capture) -> None:
    """Do the action of ``kind`` over HTTP as ``subject``."""
    client = client_for(subject)
    written = _NOTICES[kind].written
    url_kwargs: dict[str, t.Any] = {"slug": organization.slug}
    body: dict[str, t.Any] = {}
    status = 200
    if kind == "rsvp":
        _rsvp(client, make_event(organization, accept_rsvp_notes=True).pk, capture, note=written)
        return
    if kind == "follow":
        url_name, status = "follow_organization", 201
    elif kind == "membership_request":
        url_name, body = "create_membership_request", {"message": written}
    elif kind == "contact":
        Organization.objects.filter(pk=organization.pk).update(
            contact_method=Organization.ContactMethod.FORM,
            contact_email=_CONTACT_MAILBOX,
            contact_email_verified=True,
        )
        url_name, status, body = "contact_organization", 201, {"subject": "Question", "message": written}
    elif kind == "ticket":
        event = make_event(organization, requires_ticket=True)
        url_name, url_kwargs, body = "multi_tier_checkout", {"event_id": event.pk}, cart(make_free_tier(event))
    elif kind == "invitation_request":
        event = make_event(organization, accept_invitation_requests=True, event_type=Event.EventType.PRIVATE)
        url_name, status, url_kwargs = "create_invitation_request", 201, {"event_id": event.pk}
        body = {"message": written}
    else:
        event = make_event(organization)
        questionnaire = Questionnaire.objects.create(
            name="Entry questions",
            status=Questionnaire.QuestionnaireStatus.PUBLISHED,
            evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.MANUAL,
        )
        question = FreeTextQuestion.objects.create(questionnaire=questionnaire, question="Why do you come?")
        link = OrganizationQuestionnaire.objects.create(organization=organization, questionnaire=questionnaire)
        link.events.add(event)
        url_name, url_kwargs = "submit_questionnaire", {"event_id": event.pk, "questionnaire_id": questionnaire.pk}
        body = {
            "questionnaire_id": str(questionnaire.pk),
            "status": "ready",
            "free_text_answers": [{"question_id": str(question.pk), "answer": "To dance"}],
        }
    with capture(execute=True):
        response = call(client, "POST", url_name, body, **url_kwargs)
    assert response.status_code == status, response.content


def _notices_of(user: RevelUser, notification_type: str) -> list[t.Any]:
    response = client_for(user).get(reverse("api:list_notifications"))
    assert response.status_code == 200, response.content
    return [row for row in response.json()["results"] if row["notification_type"] == notification_type]


def _also_by_mail(user: RevelUser, notification_type: str) -> None:
    """Ask for this notice by mail too; some types are in-app only until the person turns mail on."""
    preferences = NotificationPreference.objects.get(user=user)
    setting = {"enabled": True, "channels": ["in_app", "email"]}
    preferences.notification_type_settings = {**preferences.notification_type_settings, notification_type: setting}
    preferences.save(update_fields=["notification_type_settings"])


def _mail_text(message: t.Any) -> str:
    alternatives = [str(content) for content, _ in getattr(message, "alternatives", [])]
    return "\n".join([str(message.subject), str(message.body), *alternatives])


@pytest.mark.parametrize(
    "kind",
    list(_NOTICES),
    ids=[f"v20-{kind}" if kind == "follow" else f"v19-{kind}" for kind in _NOTICES],
)
def test_v19_staff_notices_go_to_the_matching_permission_without_private_fields(
    organization: Organization, subject: RevelUser, django_capture_on_commit_callbacks: Capture, kind: str
) -> None:
    notice = _NOTICES[kind]
    staff = {
        permission: staff_with(organization, *([permission] if permission else []))
        for permission in (*sorted({each.permission for each in _NOTICES.values()}), "")
    }
    everybody = [organization.owner, *staff.values()]
    recipients = [organization.owner, staff[notice.permission]]
    markers = _legal_and_private(subject)
    # The contact message is mailed to the mailbox of the organization; staff get it in the app.
    if kind != "contact":
        for user in everybody:
            _also_by_mail(user, notice.notification_type)
    mail.outbox.clear()

    _act(kind, organization, subject, django_capture_on_commit_callbacks)

    for user in everybody:
        rows = _notices_of(user, notice.notification_type)
        assert len(rows) == (1 if user in recipients else 0), (user.first_name, rows)
    # Every mail that names the person, their own mails aside, went to the right addresses, one to each.
    about = [m for m in mail.outbox if subject.email in _mail_text(m) and m.to != [subject.email]]
    addresses = [_CONTACT_MAILBOX] if kind == "contact" else [user.email for user in recipients]
    assert sorted(address for message in about for address in message.to) == sorted(addresses)
    texts = [json.dumps(_notices_of(user, notice.notification_type)) for user in recipients]
    for text in [*texts, *map(_mail_text, about)]:
        assert "Me-pref" in text or not notice.named
        assert subject.email in text
        assert notice.written in text
        markers.assert_absent(text, Group.ME, where="the staff notice")


# --- organization webhooks -----------------------------------------------------------------------------------


@pytest.fixture
def webhooks_on(settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True
    settings.WEBHOOKS_GENERIC_ENABLED = True
    settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE = timezone.now() - timedelta(days=1)


def _add_destination(organization: Organization, capture: Capture, *, names: bool) -> None:
    client = client_for(staff_with(organization, "manage_webhooks"))
    body: dict[str, t.Any] = {
        "name": "Hook",
        "event_types": ["rsvp.updated", "ticket.sold"],
        "credentials": {"provider": "generic", "url": "https://1.1.1.1/hook"},
    }
    if names:
        terms = client.get(reverse("api:get_webhook_attendee_names_terms", kwargs={"slug": organization.slug}))
        assert terms.status_code == 200, terms.content
        body |= {"include_attendee_names": True, "accept_attendee_names_terms_version": terms.json()["version"]}
    with capture(execute=True):
        response = call(client, "POST", "create_webhook_destination", body, slug=organization.slug)
    assert response.status_code == 201, response.content


_GUEST_NAME = "Typed-guest-name"


def _ids_and_guest_name(markers: Markers, kind: str, subject: RevelUser) -> None:
    """Add the account id and, for a ticket, the typed guest name; both must be stored by now."""
    markers.add("me-id", Group.ME, subject.pk)
    markers.confirm_stored("me-id", "accounts.RevelUser", "id")
    if kind == "ticket":
        markers.add("me-guest", Group.ME, _GUEST_NAME)
        markers.confirm_stored("me-guest", "events.Ticket", "guest_name")


def _register(kind: str, organization: Organization, subject: RevelUser, capture: Capture) -> str:
    """RSVP or take a free ticket; return the name of the event."""
    if kind == "rsvp":
        event = make_event(organization)
        _rsvp(client_for(subject), event.pk, capture)
        return str(event.name)
    event = make_event(organization, requires_ticket=True)
    tier = make_free_tier(event)
    body = {"items": [{"tier_id": str(tier.pk), "tickets": [{"guest_name": _GUEST_NAME}]}]}
    with capture(execute=True):
        response = call(client_for(subject), "POST", "multi_tier_checkout", body, event_id=event.pk)
    assert response.status_code == 200, response.content
    return str(event.name)


_ACTIONS = {"rsvp": "rsvp.updated", "ticket": "ticket.sold"}


@pytest.mark.usefixtures("webhooks_on")
@pytest.mark.parametrize("kind", list(_ACTIONS), ids=["v23-rsvp", "v23-ticket"])
def test_v23_webhooks_hold_no_person_data_by_default(
    organization: Organization,
    subject: RevelUser,
    outside: Outside,
    django_capture_on_commit_callbacks: Capture,
    kind: str,
) -> None:
    markers = _legal_and_private(subject)
    markers.add("me-pref", Group.ME, subject.preferred_name)
    markers.confirm_stored("me-pref", "accounts.RevelUser", "preferred_name")
    markers.add("me-email", Group.ME, subject.email)
    markers.confirm_stored("me-email", "accounts.RevelUser", "email")
    _add_destination(organization, django_capture_on_commit_callbacks, names=False)

    event_name = _register(kind, organization, subject, django_capture_on_commit_callbacks)

    assert len(outside.webhooks) == 1, outside.webhooks
    body = outside.webhooks[0].body
    assert _ACTIONS[kind] in body and event_name in body
    _ids_and_guest_name(markers, kind, subject)
    markers.assert_absent(body, Group.ME, where="the webhook")


@pytest.mark.usefixtures("webhooks_on")
@pytest.mark.parametrize("kind", list(_ACTIONS), ids=["v23-rsvp", "v23-ticket"])
def test_v23_webhooks_add_the_account_name_until_the_person_objects(
    organization: Organization,
    subject: RevelUser,
    outside: Outside,
    django_capture_on_commit_callbacks: Capture,
    kind: str,
) -> None:
    markers = _legal_and_private(subject)
    markers.add("me-email", Group.ME, subject.email)
    markers.confirm_stored("me-email", "accounts.RevelUser", "email")
    _add_destination(organization, django_capture_on_commit_callbacks, names=True)

    _register(kind, organization, subject, django_capture_on_commit_callbacks)

    assert len(outside.webhooks) == 1, outside.webhooks
    body = outside.webhooks[0].body
    assert '"Me-pref"' in body
    _ids_and_guest_name(markers, kind, subject)
    markers.assert_absent(body, Group.ME, where="the webhook")

    objection = call(client_for(subject), "PUT", "set_attendee_name_sharing", {"shared": False})
    assert objection.status_code == 200, objection.content
    event_name = _register(kind, organization, subject, django_capture_on_commit_callbacks)

    assert len(outside.webhooks) == 2, outside.webhooks
    after = outside.webhooks[1].body
    assert event_name in after
    assert "Me-pref" not in after
    markers.assert_absent(after, Group.ME, where="the webhook")


@pytest.mark.usefixtures("webhooks_on")
def test_v23_webhook_destinations_need_manage_webhooks(
    organization: Organization, django_capture_on_commit_callbacks: Capture
) -> None:
    _add_destination(organization, django_capture_on_commit_callbacks, names=False)
    destination = Destination.objects.get(organization=organization)
    holder = person("holder")
    give_ticket(make_free_tier(make_event(organization, requires_ticket=True)), holder)
    who = viewers(organization, "manage_webhooks")
    new = {
        "name": "Second hook",
        "event_types": ["rsvp.updated"],
        "credentials": {"provider": "generic", "url": "https://1.1.1.1/second"},
    }
    slug = {"slug": organization.slug}
    routes: list[tuple[str, str, t.Any, dict[str, t.Any], int]] = [
        ("GET", "list_webhook_destinations", None, slug, 200),
        ("POST", "create_webhook_destination", new, slug, 201),
        ("GET", "list_webhook_deliveries", None, {**slug, "destination_id": destination.pk}, 200),
    ]
    refused = (
        (who.staff, 403),
        (who.member, 403),
        (client_for(holder), 403),
        (who.stranger, 403),
        (who.anonymous, 401),
    )

    for method, url_name, payload, url_kwargs, accepted in routes:
        for client, status in refused:
            response = call(client, method, url_name, payload, **url_kwargs)
            assert response.status_code == status, (url_name, response.content)
        for client in (who.owner, who.allowed):
            response = call(client, method, url_name, payload, **url_kwargs)
            assert response.status_code == accepted, (url_name, response.content)


# --- app tools -----------------------------------------------------------------------------------------------


@pytest.fixture
def mcp_on(settings: t.Any) -> None:
    settings.MCP_ENABLED = True


@pytest.mark.usefixtures("mcp_on")
def test_v24_app_tools_give_event_data_without_person_data(
    organization: Organization,
    subject: RevelUser,
    oauth_app: OAuthApplication,  # noqa: F811
    django_capture_on_commit_callbacks: Capture,
) -> None:
    rsvp_event = make_event(organization, name="Rsvp Evening", accept_rsvp_notes=True, potluck_open=True)
    _rsvp(client_for(subject), rsvp_event.pk, django_capture_on_commit_callbacks, note=NOTE)
    item = {"name": "Chocolate cake", "item_type": "food", "claim": True}
    created = call(client_for(subject), "POST", "create_potluck_item", item, event_id=rsvp_event.pk)
    assert created.status_code == 200, created.content

    paid_event = make_event(organization, name="Paid Evening", requires_ticket=True)
    tier = make_free_tier(paid_event, payment_method=TicketTier.PaymentMethod.ONLINE, price=Decimal("10.00"))
    ticket = give_ticket(tier, subject)
    ticket.guest_name = "Me-guest-name"
    ticket.save(update_fields=["guest_name"])
    Payment.objects.create(
        ticket=ticket,
        user=subject,
        amount=Decimal("10.00"),
        platform_fee=Decimal("0.50"),
        currency="EUR",
        status=Payment.PaymentStatus.SUCCEEDED,
        stripe_session_id="cs_tools",
        buyer_billing_snapshot={"billing_name": "Me-billing-name", "billing_email": subject.email},
    )

    questionnaire = Questionnaire.objects.create(name="Entry questions")
    question = FreeTextQuestion.objects.create(questionnaire=questionnaire, question="Why do you come?")
    org_questionnaire = OrganizationQuestionnaire.objects.create(organization=organization, questionnaire=questionnaire)
    org_questionnaire.events.add(rsvp_event)
    submission = QuestionnaireSubmission.objects.create(
        questionnaire=questionnaire, user=subject, status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY
    )
    FreeTextAnswer.objects.create(submission=submission, question=question, answer="Me-answer-words")

    markers = _legal_and_private(subject)
    for name, value, model, field in (
        ("me-pref", "Me-pref", "accounts.RevelUser", "preferred_name"),
        ("me-email", subject.email, "accounts.RevelUser", "email"),
        ("me-id", str(subject.pk), "accounts.RevelUser", "id"),
        ("me-note", NOTE, "events.EventRSVP", "note"),
        ("me-guest", "Me-guest-name", "events.Ticket", "guest_name"),
        ("me-billing", "Me-billing-name", "events.Payment", "buyer_billing_snapshot"),
        ("me-answer", "Me-answer-words", "questionnaires.FreeTextAnswer", "answer"),
    ):
        markers.add(name, Group.ME, value)
        markers.confirm_stored(name, model, field)

    mcp = McpClient(make_token(organization.owner, oauth_app))
    slug = {"slug": organization.slug}
    calls: list[tuple[str, dict[str, t.Any], str]] = [
        ("list_my_events", {}, "Rsvp Evening"),
        ("get_event", {"event_id": str(rsvp_event.pk)}, "Rsvp Evening"),
        ("get_event_revenue", {"event_id": str(paid_event.pk)}, '"10.00"'),
        ("get_event_ticket_attribution", {"event_id": str(paid_event.pk)}, '"count": 1'),
        ("get_organization_ticket_attribution", slug, '"count": 1'),
        ("get_subscription_metrics", slug, "active"),
        ("list_potluck_items", {"event_id": str(rsvp_event.pk)}, "Chocolate cake"),
        ("list_attendee_potluck_items", {"event_id": str(rsvp_event.pk)}, "Chocolate cake"),
        ("list_questionnaires", {}, "Entry questions"),
        ("get_questionnaire", {"org_questionnaire_id": str(org_questionnaire.pk)}, "Why do you come?"),
    ]
    for tool, arguments, expected in calls:
        result = mcp.call(tool, arguments)
        assert not result.get("isError"), (tool, result)
        text = json.dumps(result)
        assert expected in json.dumps(result["structuredContent"]), (tool, text)
        markers.assert_absent(text, Group.ME, where=tool)


# --- the register invite -------------------------------------------------------------------------------------


def test_v25_the_invite_link_shows_only_the_name_on_the_entry(
    organization: Organization, subject: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    staff = client_for(staff_with(organization, "manage_members"))
    tier = MembershipTier.objects.create(organization=organization, name="Gold")
    entry = {
        "full_name": "Entry Person",
        "email": subject.email,
        "tier_id": str(tier.pk),
        "valid_from": "2026-01-01T00:00:00Z",
    }
    created = call(staff, "POST", "create_member_register_record", entry, slug=organization.slug)
    assert created.status_code == 201, created.content
    record = {"slug": organization.slug, "record_id": created.json()["id"]}
    noted = call(staff, "PUT", "upsert_member_register_record_note", {"body": "Note-on-entry"}, **record)
    assert noted.status_code == 200, noted.content
    mail.outbox.clear()
    with django_capture_on_commit_callbacks(execute=True):
        invited = call(staff, "POST", "invite_member_register_record", **record)
    assert invited.status_code == 200, invited.content
    assert [message.to for message in mail.outbox] == [[subject.email]]
    found = re.search(r"/member-invite/([\w-]+)", _mail_text(mail.outbox[0]))
    assert found, mail.outbox[0].body
    markers = _legal_and_private(subject)
    for name, value, model, field in (
        ("me-email", subject.email, "events.MembershipRecord", "email"),
        ("me-note", "Note-on-entry", "events.OrganizationUserNote", "body"),
    ):
        markers.add(name, Group.HIDDEN, value)
        markers.confirm_stored(name, model, field)

    def preview(token: str) -> t.Any:
        return Client().get(reverse("api:preview_member_register_invite", kwargs={"token": token}))

    response = preview(found.group(1))
    assert response.status_code == 200, response.content
    assert response.json() == {
        "organization_name": "Host",
        "organization_slug": organization.slug,
        "full_name": "Entry Person",
    }
    markers.assert_absent(response.content.decode(), Group.ME, Group.HIDDEN)
    refused = preview(uuid.uuid4().hex)
    assert refused.status_code == 404, refused.content
    assert "Entry Person" not in refused.content.decode()
