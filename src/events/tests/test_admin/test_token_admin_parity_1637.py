"""The token admins refuse the states the token API refuses (#1637).

An event token links only tiers of its own event. An organization token needs a grant, and its personal-invitation
fields (invitee, grants) come only from ``invite_member``.
"""

import typing as t

import pytest
from django.test import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, EventToken, MembershipTier, Organization, OrganizationToken, TicketTier
from events.tests.test_admin.test_admin_edit_guard import _FormParser

pytestmark = pytest.mark.django_db


@pytest.fixture
def no_manifest_storage(settings: t.Any) -> None:
    """The change page renders unfold's static files, which have no manifest in tests."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def other_event(organization: Organization) -> Event:
    return Event.objects.create(
        organization=organization,
        name="Other",
        slug="other",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        max_attendees=10,
        start=Event.objects.get(slug="event").start,
        status="open",
        requires_ticket=True,
    )


@pytest.fixture
def other_tier(other_event: Event) -> TicketTier:
    return TicketTier.objects.create(
        event=other_event, name="Foreign", price=5, payment_method=TicketTier.PaymentMethod.ONLINE
    )


def _post_change(client: Client, url: str, edit: dict[str, list[str]]) -> t.Any:
    """GET the change page, submit its values with ``edit`` replacing entries, and return the POST response."""
    parser = _FormParser()
    parser.feed(client.get(url).content.decode())
    data: dict[str, list[str]] = {}
    for name, value in parser.pairs:
        data.setdefault(name, []).append(value)
    data["_save"] = ["Save"]
    data.update(edit)
    return client.post(url, data)


# --- EventToken ---


@pytest.mark.usefixtures("no_manifest_storage")
def test_event_token_add_refuses_a_foreign_tier(
    client: Client, superuser: RevelUser, event: Event, other_tier: TicketTier
) -> None:
    client.force_login(superuser)

    response = client.post(
        reverse("admin:events_eventtoken_add"),
        {
            "event": str(event.pk),
            "issuer": str(superuser.pk),
            "max_uses": "0",
            "ticket_tiers": [str(other_tier.pk)],
            "_save": "Save",
        },
    )

    assert response.status_code == 200
    assert "ticket_tiers" in response.context["adminform"].form.errors
    assert not EventToken.objects.exists()


@pytest.mark.usefixtures("no_manifest_storage")
def test_event_token_add_accepts_a_tier_of_the_event(
    client: Client, superuser: RevelUser, event: Event, event_ticket_tier: TicketTier
) -> None:
    client.force_login(superuser)

    response = client.post(
        reverse("admin:events_eventtoken_add"),
        {
            "event": str(event.pk),
            "issuer": str(superuser.pk),
            "max_uses": "0",
            "ticket_tiers": [str(event_ticket_tier.pk)],
            "_save": "Save",
        },
    )

    assert response.status_code == 302, response.context["adminform"].form.errors
    assert list(EventToken.objects.get().ticket_tiers.all()) == [event_ticket_tier]


@pytest.mark.usefixtures("no_manifest_storage")
def test_event_token_change_refuses_a_foreign_tier(
    client: Client, superuser: RevelUser, event_token: EventToken, other_tier: TicketTier
) -> None:
    client.force_login(superuser)
    url = reverse("admin:events_eventtoken_change", args=[event_token.pk])

    response = _post_change(client, url, {"ticket_tiers": [str(other_tier.pk)]})

    assert response.status_code == 200
    # Not listed on the picker, so the field refuses it before ``clean`` runs.
    assert "Select a valid choice" in str(response.context["adminform"].form.errors["ticket_tiers"])
    assert not event_token.ticket_tiers.exists()


@pytest.mark.usefixtures("no_manifest_storage")
def test_event_token_change_refuses_a_linked_legacy_foreign_tier_instead_of_dropping_it(
    client: Client, superuser: RevelUser, event_token: EventToken, event_ticket_tier: TicketTier, other_tier: TicketTier
) -> None:
    """A tier of another event linked before #1637 is listed and refused with the parity message, not dropped."""
    event_token.ticket_tiers.add(event_ticket_tier, other_tier)
    client.force_login(superuser)
    url = reverse("admin:events_eventtoken_change", args=[event_token.pk])

    response = _post_change(client, url, {"name": ["renamed"]})

    assert response.status_code == 200
    errors = str(response.context["adminform"].form.errors["ticket_tiers"])
    assert "Ticket tiers not found" in errors
    assert str(other_tier.pk) in errors
    assert set(event_token.ticket_tiers.all()) == {event_ticket_tier, other_tier}


@pytest.mark.usefixtures("no_manifest_storage")
def test_event_token_change_can_move_to_another_event_with_its_tiers_in_one_save(
    client: Client, superuser: RevelUser, event_token: EventToken, event_ticket_tier: TicketTier, other_tier: TicketTier
) -> None:
    event_token.ticket_tiers.add(event_ticket_tier)
    client.force_login(superuser)
    url = reverse("admin:events_eventtoken_change", args=[event_token.pk])

    response = _post_change(client, url, {"event": [str(other_tier.event_id)], "ticket_tiers": [str(other_tier.pk)]})

    assert response.status_code == 302, response.context["adminform"].form.errors
    event_token.refresh_from_db()
    assert event_token.event_id == other_tier.event_id
    assert list(event_token.ticket_tiers.all()) == [other_tier]


@pytest.mark.usefixtures("no_manifest_storage")
def test_event_token_change_accepts_a_tier_of_the_event(
    client: Client, superuser: RevelUser, event_token: EventToken, event_ticket_tier: TicketTier
) -> None:
    client.force_login(superuser)
    url = reverse("admin:events_eventtoken_change", args=[event_token.pk])

    response = _post_change(client, url, {"ticket_tiers": [str(event_ticket_tier.pk)]})

    assert response.status_code == 302
    assert list(event_token.ticket_tiers.all()) == [event_ticket_tier]


@pytest.mark.usefixtures("no_manifest_storage")
def test_event_token_change_refuses_an_event_change_with_the_old_tiers_linked(
    client: Client,
    superuser: RevelUser,
    event_token: EventToken,
    event_ticket_tier: TicketTier,
    other_event: Event,
) -> None:
    event_token.ticket_tiers.add(event_ticket_tier)
    client.force_login(superuser)
    url = reverse("admin:events_eventtoken_change", args=[event_token.pk])

    response = _post_change(client, url, {"event": [str(other_event.pk)]})

    assert response.status_code == 200
    assert "ticket_tiers" in response.context["adminform"].form.errors
    event_token.refresh_from_db()
    assert event_token.event_id != other_event.pk


@pytest.mark.usefixtures("no_manifest_storage")
def test_event_token_change_picker_lists_only_the_tiers_of_the_event(
    client: Client, superuser: RevelUser, event_token: EventToken, event_ticket_tier: TicketTier, other_tier: TicketTier
) -> None:
    client.force_login(superuser)

    response = client.get(reverse("admin:events_eventtoken_change", args=[event_token.pk]))

    queryset = response.context["adminform"].form.fields["ticket_tiers"].queryset
    assert event_ticket_tier in queryset
    assert other_tier not in queryset
    assert set(queryset) == set(event_token.event.ticket_tiers.all())


# --- OrganizationToken ---


@pytest.fixture
def invitation(
    organization: Organization,
    organization_owner_user: RevelUser,
    member_user: RevelUser,
    organization_token: OrganizationToken,
) -> OrganizationToken:
    """A personal invitation: it has an invitee."""
    OrganizationToken.objects.filter(pk=organization_token.pk).update(invitee=member_user, max_uses=1)
    organization_token.refresh_from_db()
    return organization_token


def _org_add_data(
    organization: Organization, issuer: RevelUser, tier: MembershipTier, **extra: t.Any
) -> dict[str, t.Any]:
    return {
        "organization": str(organization.pk),
        "issuer": str(issuer.pk),
        "name": "Link",
        "membership_tier": str(tier.pk),
        "max_uses": "0",
        "_save": "Save",
        **extra,
    }


@pytest.mark.usefixtures("no_manifest_storage")
def test_org_token_invitee_fields_are_not_editable(
    client: Client, superuser: RevelUser, organization_token: OrganizationToken, public_user: RevelUser
) -> None:
    client.force_login(superuser)
    url = reverse("admin:events_organizationtoken_change", args=[organization_token.pk])

    response = _post_change(
        client,
        url,
        {
            "invitee": [str(public_user.pk)],
            "invitation_notified_at_0": ["2030-01-01"],
            "invitation_notified_at_1": ["10:00:00"],
            "name": ["Renamed"],
        },
    )

    assert response.status_code == 302
    organization_token.refresh_from_db()
    assert organization_token.name == "Renamed"
    assert organization_token.invitee_id is None
    assert organization_token.invitation_notified_at is None


@pytest.mark.usefixtures("no_manifest_storage")
def test_org_token_personal_invitation_grants_are_not_editable(
    client: Client, superuser: RevelUser, invitation: OrganizationToken
) -> None:
    client.force_login(superuser)
    url = reverse("admin:events_organizationtoken_change", args=[invitation.pk])

    response = _post_change(client, url, {"grants_staff_status": ["on"], "max_uses": ["50"], "name": ["Renamed"]})

    assert response.status_code == 302
    invitation.refresh_from_db()
    assert invitation.name == "Renamed"
    assert invitation.grants_staff_status is False
    assert invitation.max_uses == 1
    assert invitation.grants_membership is True


@pytest.mark.usefixtures("no_manifest_storage")
def test_org_token_add_refuses_no_grant(
    client: Client, superuser: RevelUser, organization: Organization, organization_owner_user: RevelUser
) -> None:
    client.force_login(superuser)
    tier = MembershipTier.objects.get(organization=organization, name="General membership")

    response = client.post(reverse("admin:events_organizationtoken_add"), _org_add_data(organization, superuser, tier))

    assert response.status_code == 200
    assert "grants_membership" in response.context["adminform"].form.errors
    assert not OrganizationToken.objects.exists()


@pytest.mark.usefixtures("no_manifest_storage")
def test_org_token_add_accepts_a_grant(client: Client, superuser: RevelUser, organization: Organization) -> None:
    client.force_login(superuser)
    tier = MembershipTier.objects.get(organization=organization, name="General membership")

    response = client.post(
        reverse("admin:events_organizationtoken_add"),
        _org_add_data(organization, superuser, tier, grants_membership="on"),
    )

    assert response.status_code == 302
    assert OrganizationToken.objects.get().grants_membership is True


@pytest.mark.usefixtures("no_manifest_storage")
def test_org_token_change_refuses_toggling_to_no_grant(
    client: Client, superuser: RevelUser, organization_token: OrganizationToken
) -> None:
    client.force_login(superuser)
    url = reverse("admin:events_organizationtoken_change", args=[organization_token.pk])

    response = _post_change(client, url, {"grants_membership": []})

    assert response.status_code == 200
    assert "grants_membership" in response.context["adminform"].form.errors
    organization_token.refresh_from_db()
    assert organization_token.grants_membership is True


@pytest.mark.usefixtures("no_manifest_storage")
def test_org_token_legacy_no_grant_row_can_still_expire(
    client: Client, superuser: RevelUser, organization_token: OrganizationToken
) -> None:
    OrganizationToken.objects.filter(pk=organization_token.pk).update(grants_membership=False)
    client.force_login(superuser)
    url = reverse("admin:events_organizationtoken_change", args=[organization_token.pk])

    response = _post_change(client, url, {"expires_at_0": ["2030-01-01"], "expires_at_1": ["10:00:00"]})

    assert response.status_code == 302
    organization_token.refresh_from_db()
    assert organization_token.expires_at is not None
    assert organization_token.grants_membership is False


@pytest.mark.usefixtures("no_manifest_storage")
def test_org_token_invitation_with_a_moved_tier_shows_the_error_instead_of_failing(
    client: Client, superuser: RevelUser, invitation: OrganizationToken, organization_owner_user: RevelUser
) -> None:
    """A model error on a read-only field (the invitation's tier, moved to another organization) is shown, not a 500."""
    other = Organization.objects.create(name="Other", slug="other-1637", owner=organization_owner_user)
    assert invitation.membership_tier is not None
    MembershipTier.objects.filter(pk=invitation.membership_tier.pk).update(organization=other, name="Moved")
    client.force_login(superuser)
    url = reverse("admin:events_organizationtoken_change", args=[invitation.pk])

    response = _post_change(client, url, {"expires_at_0": ["2030-01-01"], "expires_at_1": ["10:00:00"]})

    assert response.status_code == 200
    assert "Membership tier must belong to the same organization as the token." in str(
        response.context["adminform"].form.non_field_errors()
    )
    invitation.refresh_from_db()
    assert invitation.expires_at is None or invitation.expires_at.year != 2030
