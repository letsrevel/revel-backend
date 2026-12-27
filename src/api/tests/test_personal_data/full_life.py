"""One person who has a row in every part of the platform, built as the person and the staff would do it.

:func:`build_full_life` is the entry point. The events, money and organization parts live in the sibling modules.
The values that a test looks for are markers (see ``api.tests.helpers.markers``). Values that must never be in the
export are confirmed as stored before the builder returns. The builder works in a ``django_db`` test and in a
``transaction=True`` test.
"""

import dataclasses
import io
import typing as t
from datetime import timedelta

import pyotp
from django.contrib.gis.geos import Point
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from django_google_sso.models import GoogleSSOUser
from freezegun import freeze_time
from PIL import Image

from accounts.models import DietaryPreference, EmailChange, ExternalIdentity, ReferralCode, RevelUser
from api.tests.helpers.http import mailed_token, send_mail_to_real_addresses
from api.tests.helpers.markers import Group, Markers
from api.tests.helpers.viewers import person
from events.models import Event, Organization, SeriesPass
from events.tests.access_helpers import call, client_for
from geo.models import City
from telegram.models import TelegramUser

PASSWORD = "a-Strong-password-123!"


@dataclasses.dataclass
class FullLife:
    """The person and what the tests need to know about their world."""

    user: RevelUser
    markers: Markers
    organizations: dict[str, Organization]
    main_event: Event
    rsvp_event: Event
    series_pass: SeriesPass
    owned_organization: Organization
    ids: dict[str, str]


@dataclasses.dataclass
class Build:
    """What the builder parts share."""

    markers: Markers = dataclasses.field(default_factory=Markers)
    ids: dict[str, str] = dataclasses.field(default_factory=dict)
    organizations: dict[str, Organization] = dataclasses.field(default_factory=dict)
    events: dict[str, t.Any] = dataclasses.field(default_factory=dict)
    user: RevelUser = dataclasses.field(default_factory=RevelUser)

    def mine(self, name: str, value: str | None = None) -> str:
        """A value that the person wrote."""
        return self.markers.add(name, Group.ME, value or f"mk-{name}-qz")

    def about_me(self, name: str) -> str:
        """A value that staff wrote about the person."""
        return self.markers.add(name, Group.ABOUT_ME, f"mk-{name}-qz")

    def other(self, name: str, value: t.Any = None) -> str:
        """A value about another person."""
        return self.markers.add(name, Group.OTHER, value or f"mk-{name}-qz")

    def hidden(self, name: str, value: str | None = None) -> str:
        """A value that the export never shows."""
        return self.markers.add(name, Group.HIDDEN, value or f"mk-{name}-qz")

    def secret(self, name: str, value: t.Any) -> str:
        """A credential."""
        return self.markers.add(name, Group.SECRET, value)

    def other_person(self, name: str, *, group: str = "other") -> RevelUser:
        """A person whose id, address and names must never be in the export."""
        someone = person(
            name,
            first_name=f"mk-{name}-first-qz",
            last_name=f"mk-{name}-last-qz",
            preferred_name=f"mk-{name}-pref-qz",
        )
        for field, value in (
            ("id", str(someone.pk)),
            ("email", someone.email),
            ("first_name", someone.first_name),
            ("last_name", someone.last_name),
            ("preferred_name", someone.preferred_name),
        ):
            self.other(f"{group}-{name}-{field}", value)
            self.markers.confirm_stored(f"{group}-{name}-{field}", "accounts.RevelUser", field)
        return someone

    def http(
        self,
        actor: RevelUser | None,
        method: str,
        url_name: str,
        payload: t.Any = None,
        *,
        expect: int = 200,
        **url_kwargs: t.Any,
    ) -> t.Any:
        """Call a route as ``actor``, run what it queues, and check the status."""
        client = client_for(RevelUser.objects.get(pk=actor.pk)) if actor else Client()
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = call(client, method, url_name, payload, **url_kwargs)
        assert response.status_code == expect, (url_name, response.status_code, response.content)
        return response.json() if response.content else None

    def path(self, actor: RevelUser, method: str, path: str, payload: t.Any = None) -> t.Any:
        """Like :meth:`http` for a route without a url name."""
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = client_for(actor).generic(method, path, data=payload or "{}", content_type="application/json")
        assert response.status_code == 200, (path, response.content)
        return response.json()

    def upload(self, url_name: str, field: str, name: str, **url_kwargs: t.Any) -> t.Any:
        """Upload a small PNG as the person."""
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), "purple").save(buffer, format="PNG")
        file = SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = client_for(self.user).post(reverse(f"api:{url_name}", kwargs=url_kwargs), data={field: file})
        assert response.status_code == 200, (url_name, response.content)
        return response.json()

    def refresh(self) -> RevelUser:
        """Read the person again."""
        self.user = RevelUser.objects.get(pk=self.user.pk)
        return self.user


def _register(build: Build) -> None:
    """Register, verify and fill the profile."""
    inviter = build.other_person("inviter")
    ReferralCode.objects.create(user=inviter, code="FRIENDLY1")
    email = build.mine("me-old-email", "mk-me-old-qz@example.com")
    first = build.mine("me-first")
    last = build.mine("me-last")
    build.http(
        None,
        "POST",
        "register-account",
        {
            "email": email,
            "password1": PASSWORD,
            "password2": PASSWORD,
            "first_name": first,
            "last_name": last,
            "referral_code": "FRIENDLY1",
            "accept_toc_and_privacy": True,
        },
        expect=201,
    )
    build.http(None, "POST", "verify-email", {"token": mailed_token(email)})
    build.user = RevelUser.objects.get(email=email)
    build.ids["user"] = str(build.user.pk)
    build.http(
        build.user,
        "PUT",
        "update-profile",
        {
            "first_name": first,
            "last_name": last,
            "preferred_name": build.mine("me-pref"),
            "pronouns": build.mine("me-pronouns"),
            "bio": build.mine("me-bio"),
        },
    )
    phone = build.mine("me-phone", "+4366000111222")
    RevelUser.objects.filter(pk=build.user.pk).update(phone_number=phone)
    build.refresh()
    build.upload("upload-profile-picture", "profile_picture", "me.png")


def _preferences(build: Build) -> None:
    """Food needs, city and list choice, notification settings."""
    build.http(
        build.user,
        "POST",
        "create-dietary-restriction",
        {
            "food_item_name": build.mine("me-food-public"),
            "restriction_type": "allergy",
            "notes": build.mine("me-diet-note-public"),
            "is_public": True,
        },
        expect=201,
    )
    build.http(
        build.user,
        "POST",
        "create-dietary-restriction",
        {
            "food_item_name": build.mine("me-food-private"),
            "restriction_type": "intolerant",
            "notes": build.mine("me-diet-note-private"),
            "is_public": False,
        },
        expect=201,
    )
    preference, _ = DietaryPreference.objects.get_or_create(name="Vegan")
    build.http(
        build.user,
        "POST",
        "add-dietary-preference",
        {"preference_id": str(preference.pk), "comment": build.mine("me-diet-comment"), "is_public": True},
        expect=201,
    )
    city = City.objects.create(
        name="mk-me-city-qz",
        ascii_name="mk-me-city-qz",
        country="Austria",
        iso2="AT",
        iso3="AUT",
        city_id=990001,
        location=Point(16.37, 48.2),
    )
    build.ids["city"] = str(city.pk)
    build.http(
        build.user, "PUT", "update_general_preferences", {"city_id": city.pk, "show_me_on_attendee_list": "always"}
    )
    build.path(
        build.user,
        "PATCH",
        "/api/notification-preferences",
        '{"enabled_channels": ["in_app", "email"], "digest_frequency": "weekly", "event_reminders_enabled": false}',
    )
    club = build.organizations["club"]
    build.path(build.user, "PUT", f"/api/notification-preferences/muted-organizations/{club.pk}")


def _identities(build: Build) -> None:
    """Linked identities, Telegram, billing profile."""
    ExternalIdentity.objects.create(
        user=build.user,
        provider="example-id",
        subject=build.mine("me-identity-subject"),
        email=build.mine("me-identity-email", "mk-me-identity-qz@example.com"),
    )
    GoogleSSOUser.objects.create(
        user=build.user, google_id=build.mine("me-google-id"), picture_url="https://example.com/p.png", locale="en"
    )
    TelegramUser.objects.create(
        user=build.user,
        telegram_id=int(build.mine("me-telegram-id", "7700112233")),
        telegram_username=build.mine("me-telegram-name"),
    )
    build.http(
        build.user,
        "POST",
        "create_billing_profile",
        {
            "billing_name": build.mine("me-billing-name"),
            "billing_address": build.mine("me-billing-address"),
            "billing_email": build.mine("me-billing-email", "mk-me-billing-qz@example.com"),
            "vat_country_code": "IT",
        },
        expect=201,
    )


def _change_email(build: Build) -> None:
    """The person has a past address."""
    new_email = build.mine("me-email", "mk-me-new-qz@example.com")
    build.http(build.user, "POST", "email-change-request", {"new_email": new_email, "password": PASSWORD})
    build.http(None, "POST", "email-change-confirm", {"token": mailed_token(new_email)})
    assert build.refresh().email == new_email


def _two_factor(build: Build) -> None:
    """Two-factor sign-in."""
    uri = build.http(build.user, "GET", "setup-otp")["uri"]
    secret = pyotp.parse_uri(uri).secret
    with freeze_time(timezone.now()):  # the code must not expire between these two steps
        build.http(build.user, "POST", "enable-otp", {"otp": pyotp.TOTP(secret).now(), "password": PASSWORD})
    user = build.refresh()
    assert user.totp_active
    # The column is encrypted, so the database cannot be searched for it; the model reads it back.
    assert user.totp_secret == secret
    build.secret("secret-totp", secret)
    build.markers.stored.add("secret-totp")
    build.secret("secret-password-hash", user.password)
    build.markers.confirm_stored("secret-password-hash", "accounts.RevelUser", "password")


def build_full_life() -> FullLife:
    """Build the person with a row in every exported section (the outside world must be faked)."""
    # Imported here: both modules build on this one.
    from api.tests.test_personal_data import full_life_events, full_life_money

    build = Build()
    send_mail_to_real_addresses()
    _register(build)
    full_life_events.make_organizations(build)
    full_life_events.make_series(build)
    _preferences(build)
    _identities(build)
    full_life_money.referral(build)
    full_life_events.tickets(build)
    full_life_money.payments(build)
    full_life_money.memberships(build)
    full_life_events.attendance(build)
    full_life_events.community(build)
    full_life_events.own_organization(build)
    _change_email(build)
    _two_factor(build)
    build.http(build.user, "PUT", "update-language", {"language": "it"})
    full_life_events.records_of_staff(build)
    return FullLife(
        user=build.refresh(),
        markers=build.markers,
        organizations=build.organizations,
        main_event=build.events["main"],
        rsvp_event=build.events["rsvp"],
        series_pass=build.events["series_pass"],
        owned_organization=build.organizations["own"],
        ids=build.ids,
    )


def give_organization_away(full_life: FullLife) -> None:
    """Let the account be deleted: somebody else owns the organization and the email change is over 72 h old."""
    heir = person("heir")
    Organization.objects.filter(pk=full_life.owned_organization.pk).update(owner=heir)
    ago = timezone.now() - timedelta(hours=100)
    EmailChange.objects.filter(user=full_life.user).update(changed_at=ago, expires_at=ago + timedelta(hours=72))
    RevelUser.objects.filter(pk=full_life.user.pk).update(email_changed_at=ago)
