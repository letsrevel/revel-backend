"""The name check: what staff see about a similar name, and when the register link waits for it."""

import pytest

from accounts.models import RevelUser
from api.tests.helpers.access import act, assert_accepted, places, rsvp, run_job
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.telegram import link_telegram, press
from api.tests.helpers.viewers import person
from events.models import Event, MembershipRecord, OrganizationMembershipRequest

pytestmark = pytest.mark.django_db

_ENTRY_NAME = ("Marlowe", "Quillfeather")


def _ban_name(organizer: Organizer) -> str:
    """A blacklist entry that has only a name; return its id."""
    payload = {"first_name": _ENTRY_NAME[0], "last_name": _ENTRY_NAME[1], "reason": "House rules"}
    return str(organizer.do("POST", "create_blacklist_entry", payload, slug=organizer.slug)["id"])


def _similar(name: str) -> RevelUser:
    return person(name, first_name="Marlow", last_name=_ENTRY_NAME[1])


def _assert_name_check(user: RevelUser, event: Event) -> None:
    response = rsvp(user, event)
    assert response.status_code == 400, response.content
    assert response.json()["reason_code"] == "verification_required", response.content


def _similar_as_staff_read_it(organizer: Organizer, user: RevelUser) -> list[dict[str, str]]:
    listed = organizer.do("GET", "list_membership_requests", slug=organizer.slug)["results"]
    request = OrganizationMembershipRequest.objects.get(user=user)
    (row,) = [item for item in listed if item["id"] == str(request.pk)]
    return list(row["similar_blacklist_entries"])


@pytest.mark.parametrize("route", ["web", "telegram"])
def test_a85_staff_see_the_similar_name_on_a_membership_request(organizer: Organizer, route: str) -> None:
    """The request that staff read names the blacklist entry that the applicant resembles."""
    entry_id = _ban_name(organizer)
    tier = organizer.membership_tier("Regular")
    applicant, other = _similar("applicant"), person("ana")
    _assert_name_check(applicant, organizer.event())
    for index, user in enumerate((applicant, other)):
        if route == "web":
            assert_accepted(act(user, "POST", "create_membership_request", slug=organizer.slug))
        else:
            link_telegram(user, 1000 + index)
            press(user, f"become_member:{organizer.organization.pk}")

    seen = _similar_as_staff_read_it(organizer, applicant)

    assert seen == [{"id": entry_id, "name": " ".join(_ENTRY_NAME)}]
    assert _similar_as_staff_read_it(organizer, other) == []
    request = OrganizationMembershipRequest.objects.get(user=applicant)
    approved = act(
        organizer.owner,
        "POST",
        "approve_membership_request",
        {"tier_id": str(tier.pk)},
        slug=organizer.slug,
        request_id=request.pk,
    )
    assert approved.status_code == 204, approved.content


def _register(organizer: Organizer, user: RevelUser) -> MembershipRecord:
    """Staff write the person into the member register; the person has not linked the entry."""
    payload = {
        "full_name": f"{user.first_name} {user.last_name}",
        "email": user.email,
        "tier_id": str(organizer.membership_tier(f"Level {user.pk}").pk),
        "valid_from": "2026-01-01T00:00:00Z",
    }
    created = organizer.do("POST", "create_member_register_record", payload, slug=organizer.slug)
    return MembershipRecord.objects.get(pk=created["id"])


def test_a68_the_register_link_waits_for_the_name_check(organizer: Organizer) -> None:
    """A register entry is not linked automatically to a person whose name still needs the check."""
    _ban_name(organizer)
    event, members_event = organizer.event(), organizer.event(event_type="members-only")
    applicant, other = _similar("applicant"), person("ana")
    _assert_name_check(applicant, event)
    entry, other_entry = _register(organizer, applicant), _register(organizer, other)
    run_job("events.auto_link_member_records", str(other.pk))
    other_entry.refresh_from_db()
    assert other_entry.user_id == other.pk
    assert_accepted(rsvp(other, members_event))
    assert places(other, members_event) == (0, 1)

    run_job("events.auto_link_member_records", str(applicant.pk))

    entry.refresh_from_db()
    assert entry.user_id is None
    answer = rsvp(applicant, event)
    assert answer.status_code == 400, answer.content
    assert answer.json()["reason_code"] == "verification_required", answer.content
