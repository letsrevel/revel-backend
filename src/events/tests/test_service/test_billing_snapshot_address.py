"""Structured buyer billing address: checkout schema, snapshot and profile save."""

import typing as t
from unittest.mock import patch

import pytest
from django.db.models import QuerySet
from django.utils import timezone

from accounts.models import RevelUser, UserBillingProfile
from events.models.attendee_invoice import BuyerBillingSnapshot
from events.schema.checkout import BuyerBillingInfoSchema
from events.service.billing_profile import _build_billing_snapshot, _save_billing_to_profile
from events.utils.billing_address import snapshot_buyer_postal_address

ADDRESS: dict[str, str] = {
    "billing_address_line1": "Mariahilfer Str. 1",
    "billing_address_line2": "Top 4",
    "billing_postal_code": "1070",
    "billing_city": "Vienna",
    "billing_subdivision": "Wien",
    "billing_country_code": "at",
}
KEYS = list(ADDRESS)


def _info(**kwargs: str) -> BuyerBillingInfoSchema:
    return BuyerBillingInfoSchema.model_validate({"billing_name": "X", **kwargs})


def _snapshot(info: BuyerBillingInfoSchema) -> BuyerBillingSnapshot:
    return _build_billing_snapshot(info, vat_id_validated=False, reverse_charge=False, vat_id_status="none")


def test_snapshot_carries_structured_buyer_address() -> None:
    snapshot = _snapshot(_info(**ADDRESS))

    assert snapshot["billing_country_code"] == "AT"
    assert snapshot["billing_city"] == "Vienna"
    address = snapshot_buyer_postal_address(snapshot)
    assert address.is_complete
    assert address.line2 == "Top 4"


def test_old_client_payload_still_works() -> None:
    snapshot = _snapshot(_info())

    assert all(snapshot[k] == "" for k in KEYS)  # type: ignore[literal-required]


def test_buyer_country_falls_back_to_vat_prefix() -> None:
    snapshot = _snapshot(_info(vat_id="EL123456789"))

    assert snapshot_buyer_postal_address(snapshot).country_code == "GR"


def test_snapshot_without_new_keys_reads_as_empty() -> None:
    legacy = t.cast(
        BuyerBillingSnapshot,
        {
            "billing_name": "X",
            "vat_id": "",
            "vat_country_code": "",
            "vat_id_validated": False,
            "billing_address": "",
            "billing_email": "",
            "reverse_charge": False,
        },
    )

    assert snapshot_buyer_postal_address(legacy).is_empty


@pytest.mark.django_db
def test_save_to_profile_stores_structured_address(django_user_model: type[RevelUser]) -> None:
    user = django_user_model.objects.create_user(username="buyer@example.com", email="buyer@example.com", password="p")

    _save_billing_to_profile(user, _info(**ADDRESS))

    profile = UserBillingProfile.objects.get(user=user)
    assert profile.billing_address_line1 == "Mariahilfer Str. 1"
    assert profile.billing_postal_code == "1070"
    assert profile.billing_country_code == "AT"


@pytest.mark.django_db
def test_save_to_profile_keeps_structured_address_when_client_sends_none(
    django_user_model: type[RevelUser],
) -> None:
    """An older client that omits the structured fields must not wipe the saved profile address."""
    user = django_user_model.objects.create_user(username="old@example.com", email="old@example.com", password="p")
    _save_billing_to_profile(user, _info(**ADDRESS))

    _save_billing_to_profile(user, _info(billing_address="Free text 1"))

    profile = UserBillingProfile.objects.get(user=user)
    assert profile.billing_address == "Free text 1"
    assert profile.billing_address_line1 == "Mariahilfer Str. 1"
    assert profile.billing_city == "Vienna"
    assert profile.billing_country_code == "AT"


@pytest.mark.django_db
def test_save_to_profile_updates_only_the_structured_fields_sent(django_user_model: type[RevelUser]) -> None:
    user = django_user_model.objects.create_user(username="new@example.com", email="new@example.com", password="p")
    _save_billing_to_profile(user, _info(**ADDRESS))

    _save_billing_to_profile(user, _info(billing_city="Graz"))

    profile = UserBillingProfile.objects.get(user=user)
    assert profile.billing_city == "Graz"
    assert profile.billing_address_line1 == "Mariahilfer Str. 1"


def test_greek_billing_country_is_stored_as_iso_gr() -> None:
    """EN 16931 wants ISO ``GR`` for the address, so the VAT prefix ``el`` is accepted and normalized."""
    snapshot = _snapshot(_info(billing_country_code="el"))

    assert snapshot["billing_country_code"] == "GR"


@pytest.mark.django_db
def test_save_to_profile_resets_vies_state_when_vat_id_changes(django_user_model: type[RevelUser]) -> None:
    """A different VAT ID must not inherit the previous one's validated flag."""
    user = django_user_model.objects.create_user(username="vat@example.com", email="vat@example.com", password="p")
    UserBillingProfile.objects.create(
        user=user,
        vat_id="ATU12345678",
        vat_country_code="AT",
        vat_id_validated=True,
        vat_id_validated_at=timezone.now(),
        vies_request_identifier="req",
    )

    _save_billing_to_profile(user, _info(vat_id="DE123456789", vat_country_code="DE"))

    profile = UserBillingProfile.objects.get(user=user)
    assert profile.vat_id == "DE123456789"
    assert profile.vat_id_validated is False
    assert profile.vat_id_validated_at is None
    assert profile.vies_request_identifier == ""


@pytest.mark.django_db
def test_save_to_profile_keeps_vies_state_when_vat_id_unchanged(django_user_model: type[RevelUser]) -> None:
    user = django_user_model.objects.create_user(username="vat2@example.com", email="vat2@example.com", password="p")
    UserBillingProfile.objects.create(user=user, vat_id="ATU12345678", vat_country_code="AT", vat_id_validated=True)

    _save_billing_to_profile(user, _info(vat_id="ATU12345678", vat_country_code="AT"))

    assert UserBillingProfile.objects.get(user=user).vat_id_validated is True


@pytest.mark.django_db
def test_save_to_profile_keeps_vies_state_when_only_formatting_differs(django_user_model: type[RevelUser]) -> None:
    user = django_user_model.objects.create_user(username="vat3@example.com", email="vat3@example.com", password="p")
    UserBillingProfile.objects.create(user=user, vat_id="ATU12345678", vat_country_code="AT", vat_id_validated=True)

    _save_billing_to_profile(user, _info(vat_id=" atu12345678 ", vat_country_code="AT"))

    assert UserBillingProfile.objects.get(user=user).vat_id_validated is True


@pytest.mark.django_db
def test_save_to_profile_records_fresh_vies_result_when_vat_id_changes(django_user_model: type[RevelUser]) -> None:
    user = django_user_model.objects.create_user(username="vat4@example.com", email="vat4@example.com", password="p")
    UserBillingProfile.objects.create(user=user, vat_id="ATU12345678", vat_country_code="AT", vat_id_validated=True)

    _save_billing_to_profile(user, _info(vat_id="DE123456789", vat_country_code="DE"), vat_id_validated=True)

    profile = UserBillingProfile.objects.get(user=user)
    assert profile.vat_id == "DE123456789"
    assert profile.vat_id_validated is True
    assert profile.vat_id_validated_at is not None


@pytest.mark.django_db
def test_save_to_profile_derives_country_from_vat_id_prefix(django_user_model: type[RevelUser]) -> None:
    """A blank or conflicting submitted country is ignored: the ID's own prefix wins."""
    user = django_user_model.objects.create_user(username="vat5@example.com", email="vat5@example.com", password="p")

    _save_billing_to_profile(user, _info(vat_id="ATU12345678", vat_country_code="DE"))
    assert UserBillingProfile.objects.get(user=user).vat_country_code == "AT"

    _save_billing_to_profile(user, _info(vat_id="ATU12345678"))
    assert UserBillingProfile.objects.get(user=user).vat_country_code == "AT"


@pytest.mark.django_db
def test_save_to_profile_keeps_vies_state_when_only_inner_spaces_differ(django_user_model: type[RevelUser]) -> None:
    user = django_user_model.objects.create_user(username="vat6@example.com", email="vat6@example.com", password="p")
    UserBillingProfile.objects.create(user=user, vat_id="DE123456789", vat_country_code="DE", vat_id_validated=True)

    _save_billing_to_profile(user, _info(vat_id="DE 123456789", vat_country_code="DE"))

    assert UserBillingProfile.objects.get(user=user).vat_id_validated is True


@pytest.mark.django_db
def test_save_to_profile_survives_a_profile_deleted_between_two_statements(
    django_user_model: type[RevelUser],
) -> None:
    """#1701: a profile deleted right after an unlocked get_or_create must not 500; one locked call recreates it."""
    user = django_user_model.objects.create_user(username="race@example.com", email="race@example.com", password="p")
    real_get_or_create = QuerySet.get_or_create

    def get_or_create_then_delete(self: QuerySet[t.Any], *args: t.Any, **kwargs: t.Any) -> tuple[t.Any, bool]:
        result = real_get_or_create(self, *args, **kwargs)
        if self.model is UserBillingProfile and not self.query.select_for_update:
            UserBillingProfile.objects.filter(user=user).delete()  # the buyer's DELETE /billing-profile
        return result

    with patch.object(QuerySet, "get_or_create", get_or_create_then_delete):
        _save_billing_to_profile(user, _info(**ADDRESS))

    assert UserBillingProfile.objects.get(user=user).billing_city == "Vienna"
