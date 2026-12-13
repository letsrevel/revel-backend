"""Tests for the org-visibility rule service (#1882).

Covers the event-to-org requirement table, the raise path of ``ensure_org_visibility`` and the
lowering guard ``check_org_lowering``.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from common.concurrency import etag_for
from events.exceptions import (
    OrgVisibilityBelowLiveEventsError,
    OrgVisibilityChangeNotPermittedError,
    OrgVisibilityTooLowError,
)
from events.models import Event, Organization
from events.service.org_visibility import (
    allowed_org_visibilities,
    check_org_lowering,
    ensure_org_visibility,
    lock_organization,
    required_org_visibility,
)

pytestmark = pytest.mark.django_db

Visibility = Organization.Visibility

LIVE_STATUSES = {"open", "closed"}
EXPECTED_ORG_NEED: dict[str, str | None] = {
    "public": "unlisted",
    "unlisted": "unlisted",
    "private": "unlisted",
    "members-only": "members-only",
    "staff-only": None,
}
ALLOWED_FOR: dict[str, list[str]] = {
    "unlisted": ["public", "unlisted"],
    "members-only": ["public", "unlisted", "members-only"],
}
# Which org visibilities already meet a requirement (public > unlisted > members-only > staff-only).
SATISFIES: dict[str, set[str]] = {
    "public": {"unlisted", "members-only"},
    "unlisted": {"unlisted", "members-only"},
    "members-only": {"members-only"},
    "staff-only": set(),
}

REQUIREMENT_CASES = [
    (visibility, status, is_template)
    for visibility in Event.Visibility.values
    for status in Event.EventStatus.values
    for is_template in (True, False)
]


def _set_visibility(organization: Organization, visibility: Organization.Visibility) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=visibility)
    organization.refresh_from_db()


def _make_event(
    organization: Organization,
    *,
    status: str,
    visibility: str,
    ended: bool = False,
    is_template: bool = False,
) -> Event:
    now = timezone.now()
    start, end = (
        (now - timedelta(days=2), now - timedelta(days=1))
        if ended
        else (
            now + timedelta(days=1),
            now + timedelta(days=2),
        )
    )
    suffix = uuid4().hex[:8]
    return Event.objects.create(
        organization=organization,
        name=f"Event {suffix}",
        slug=f"event-{suffix}",
        visibility=visibility,
        status=status,
        start=start,
        end=end,
        is_template=is_template,
        requires_ticket=False,
    )


@pytest.fixture
def other_organization(organization_owner_user: RevelUser) -> Organization:
    return Organization.objects.create(name="Other Org", slug="other-org", owner=organization_owner_user)


# --- required_org_visibility / allowed_org_visibilities -----------------------------------------


@pytest.mark.parametrize(("visibility", "status", "is_template"), REQUIREMENT_CASES)
def test_required_org_visibility_table(visibility: str, status: str, is_template: bool) -> None:
    if is_template or status not in LIVE_STATUSES:
        expected: str | None = None
    else:
        expected = EXPECTED_ORG_NEED[visibility]

    future = timezone.now() + timedelta(days=1)
    result = required_org_visibility(status, visibility, end=future, is_template=is_template)

    assert (None if result is None else str(result)) == expected


@pytest.mark.parametrize(
    ("visibility", "end_offset", "expected"),
    [
        (Event.Visibility.PUBLIC, timedelta(days=-1), None),
        (Event.Visibility.MEMBERS_ONLY, timedelta(days=-1), None),
        (Event.Visibility.PUBLIC, timedelta(days=1), "unlisted"),
        (Event.Visibility.MEMBERS_ONLY, timedelta(days=1), "members-only"),
        (Event.Visibility.PUBLIC, None, "unlisted"),
    ],
    ids=["public-ended", "members-only-ended", "public-future", "members-only-future", "public-no-end"],
)
def test_required_org_visibility_depends_on_end(
    visibility: str,
    end_offset: timedelta | None,
    expected: str | None,
) -> None:
    end = None if end_offset is None else timezone.now() + end_offset

    result = required_org_visibility("open", visibility, end=end)

    assert (None if result is None else str(result)) == expected


@pytest.mark.parametrize(
    ("required", "expected"),
    [
        (Visibility.UNLISTED, ["public", "unlisted"]),
        (Visibility.MEMBERS_ONLY, ["public", "unlisted", "members-only"]),
    ],
)
def test_allowed_org_visibilities(required: Organization.Visibility, expected: list[str]) -> None:
    assert [str(v) for v in allowed_org_visibilities(required)] == expected


# --- ensure_org_visibility ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("org_visibility", "required"),
    [
        (Visibility.PUBLIC, Visibility.UNLISTED),
        (Visibility.PUBLIC, Visibility.MEMBERS_ONLY),
        (Visibility.UNLISTED, Visibility.UNLISTED),
        (Visibility.UNLISTED, Visibility.MEMBERS_ONLY),
        (Visibility.MEMBERS_ONLY, Visibility.MEMBERS_ONLY),
    ],
)
@pytest.mark.parametrize("requested", [None, Visibility.PUBLIC])
def test_ensure_noop_when_org_already_meets_requirement(
    organization: Organization,
    org_visibility: Organization.Visibility,
    required: Organization.Visibility,
    requested: Organization.Visibility | None,
) -> None:
    _set_visibility(organization, org_visibility)

    ensure_org_visibility(lock_organization(organization.pk), before=None, after=required, requested=requested)

    organization.refresh_from_db()
    assert organization.visibility == org_visibility


@pytest.mark.parametrize(
    ("org_visibility", "required"),
    [
        (Visibility.MEMBERS_ONLY, Visibility.UNLISTED),
        (Visibility.STAFF_ONLY, Visibility.UNLISTED),
        (Visibility.STAFF_ONLY, Visibility.MEMBERS_ONLY),
    ],
)
def test_ensure_raises_when_org_below_and_no_request(
    organization: Organization,
    org_visibility: Organization.Visibility,
    required: Organization.Visibility,
) -> None:
    _set_visibility(organization, org_visibility)

    with pytest.raises(OrgVisibilityTooLowError) as exc_info:
        ensure_org_visibility(lock_organization(organization.pk), before=None, after=required, requested=None)

    assert exc_info.value.required_min == required
    assert exc_info.value.current == org_visibility
    assert exc_info.value.allowed == ALLOWED_FOR[required]
    organization.refresh_from_db()
    assert organization.visibility == org_visibility


@pytest.mark.parametrize(
    ("org_visibility", "required", "requested"),
    [
        (Visibility.MEMBERS_ONLY, Visibility.UNLISTED, Visibility.PUBLIC),
        (Visibility.MEMBERS_ONLY, Visibility.UNLISTED, Visibility.UNLISTED),
        (Visibility.STAFF_ONLY, Visibility.UNLISTED, Visibility.PUBLIC),
        (Visibility.STAFF_ONLY, Visibility.UNLISTED, Visibility.UNLISTED),
        (Visibility.STAFF_ONLY, Visibility.MEMBERS_ONLY, Visibility.PUBLIC),
        (Visibility.STAFF_ONLY, Visibility.MEMBERS_ONLY, Visibility.UNLISTED),
        (Visibility.STAFF_ONLY, Visibility.MEMBERS_ONLY, Visibility.MEMBERS_ONLY),
    ],
)
def test_ensure_raises_org_to_requested_when_allowed(
    organization: Organization,
    org_visibility: Organization.Visibility,
    required: Organization.Visibility,
    requested: Organization.Visibility,
) -> None:
    _set_visibility(organization, org_visibility)

    ensure_org_visibility(
        lock_organization(organization.pk), before=None, after=required, requested=requested, can_change_org=True
    )

    organization.refresh_from_db()
    assert organization.visibility == requested


def test_ensure_refuses_an_allowed_value_without_the_org_edit_right(organization: Organization) -> None:
    """``org_visibility`` changes the org: without ``can_change_org`` it is refused and the org stays."""
    _set_visibility(organization, Visibility.STAFF_ONLY)

    with pytest.raises(OrgVisibilityChangeNotPermittedError):
        ensure_org_visibility(
            lock_organization(organization.pk), before=None, after=Visibility.UNLISTED, requested=Visibility.PUBLIC
        )

    organization.refresh_from_db()
    assert organization.visibility == Visibility.STAFF_ONLY


@pytest.mark.parametrize("can_change_org", [True, False])
def test_too_low_error_reports_whether_the_requester_can_change_the_org(
    organization: Organization, can_change_org: bool
) -> None:
    _set_visibility(organization, Visibility.STAFF_ONLY)

    with pytest.raises(OrgVisibilityTooLowError) as exc_info:
        ensure_org_visibility(
            lock_organization(organization.pk),
            before=None,
            after=Visibility.UNLISTED,
            requested=None,
            can_change_org=can_change_org,
        )

    assert exc_info.value.can_change_org is can_change_org


@pytest.mark.parametrize(
    ("org_visibility", "required", "requested"),
    [
        (Visibility.MEMBERS_ONLY, Visibility.UNLISTED, Visibility.MEMBERS_ONLY),
        (Visibility.STAFF_ONLY, Visibility.UNLISTED, Visibility.MEMBERS_ONLY),
        (Visibility.STAFF_ONLY, Visibility.UNLISTED, Visibility.STAFF_ONLY),
        (Visibility.STAFF_ONLY, Visibility.MEMBERS_ONLY, Visibility.STAFF_ONLY),
    ],
)
def test_ensure_raises_when_requested_not_allowed(
    organization: Organization,
    org_visibility: Organization.Visibility,
    required: Organization.Visibility,
    requested: Organization.Visibility,
) -> None:
    _set_visibility(organization, org_visibility)

    with pytest.raises(OrgVisibilityTooLowError):
        ensure_org_visibility(lock_organization(organization.pk), before=None, after=required, requested=requested)

    organization.refresh_from_db()
    assert organization.visibility == org_visibility


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (Visibility.UNLISTED, Visibility.UNLISTED),
        (Visibility.UNLISTED, Visibility.MEMBERS_ONLY),
        (Visibility.MEMBERS_ONLY, Visibility.MEMBERS_ONLY),
        (Visibility.UNLISTED, None),
    ],
)
def test_ensure_noop_when_requirement_does_not_increase(
    organization: Organization,
    before: Organization.Visibility | None,
    after: Organization.Visibility | None,
) -> None:
    _set_visibility(organization, Visibility.STAFF_ONLY)

    ensure_org_visibility(lock_organization(organization.pk), before=before, after=after, requested=None)

    organization.refresh_from_db()
    assert organization.visibility == Visibility.STAFF_ONLY


def test_ensure_uses_visibility_read_under_lock(organization: Organization) -> None:
    """A concurrent raise is seen: the fresh locked value must not cause a 409."""
    _set_visibility(organization, Visibility.STAFF_ONLY)
    Organization.objects.filter(pk=organization.pk).update(visibility=Visibility.PUBLIC)

    ensure_org_visibility(lock_organization(organization.pk), before=None, after=Visibility.UNLISTED, requested=None)

    organization.refresh_from_db()
    assert organization.visibility == Visibility.PUBLIC


def test_ensure_without_lock_raises_on_increase(organization: Organization) -> None:
    _set_visibility(organization, Visibility.STAFF_ONLY)

    with pytest.raises(RuntimeError):
        ensure_org_visibility(None, before=None, after=Visibility.UNLISTED, requested=Visibility.PUBLIC)

    organization.refresh_from_db()
    assert organization.visibility == Visibility.STAFF_ONLY


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (Visibility.UNLISTED, Visibility.UNLISTED),
        (Visibility.UNLISTED, Visibility.MEMBERS_ONLY),
        (None, None),
    ],
)
def test_ensure_without_lock_noop_when_not_increasing(
    organization: Organization,
    before: Organization.Visibility | None,
    after: Organization.Visibility | None,
) -> None:
    _set_visibility(organization, Visibility.STAFF_ONLY)

    ensure_org_visibility(None, before=before, after=after, requested=None)

    organization.refresh_from_db()
    assert organization.visibility == Visibility.STAFF_ONLY


# --- check_org_lowering -------------------------------------------------------------------------


@pytest.mark.parametrize("new_visibility", [Visibility.MEMBERS_ONLY, Visibility.STAFF_ONLY])
def test_lowering_blocked_by_live_public_event(
    organization: Organization,
    new_visibility: Organization.Visibility,
) -> None:
    # Start above the target: only a real lowering is refused (#1882).
    Organization.objects.filter(pk=organization.pk).update(visibility=Visibility.PUBLIC)
    organization.refresh_from_db()
    _make_event(organization, status="open", visibility=Event.Visibility.PUBLIC)

    with pytest.raises(OrgVisibilityBelowLiveEventsError) as exc_info:
        check_org_lowering(organization, new_visibility)

    assert exc_info.value.required_min == "unlisted"
    assert exc_info.value.blocking_events == 1


@pytest.mark.parametrize("new_visibility", [Visibility.UNLISTED, Visibility.PUBLIC])
def test_lowering_allowed_with_live_public_event(
    organization: Organization,
    new_visibility: Organization.Visibility,
) -> None:
    _make_event(organization, status="open", visibility=Event.Visibility.PUBLIC)

    check_org_lowering(organization, new_visibility)


def test_lowering_to_members_only_allowed_with_live_members_only_event(organization: Organization) -> None:
    _make_event(organization, status="closed", visibility=Event.Visibility.MEMBERS_ONLY)

    check_org_lowering(organization, Visibility.MEMBERS_ONLY)


def test_lowering_to_staff_only_blocked_by_live_members_only_event(organization: Organization) -> None:
    _make_event(organization, status="open", visibility=Event.Visibility.MEMBERS_ONLY)

    with pytest.raises(OrgVisibilityBelowLiveEventsError) as exc_info:
        check_org_lowering(organization, Visibility.STAFF_ONLY)

    assert exc_info.value.required_min == "members-only"
    assert exc_info.value.blocking_events == 1


def test_lowering_counts_both_kinds_of_live_events(organization: Organization) -> None:
    _make_event(organization, status="open", visibility=Event.Visibility.PUBLIC)
    _make_event(organization, status="open", visibility=Event.Visibility.MEMBERS_ONLY)

    with pytest.raises(OrgVisibilityBelowLiveEventsError) as exc_info:
        check_org_lowering(organization, Visibility.STAFF_ONLY)

    assert exc_info.value.required_min == "unlisted"
    assert exc_info.value.blocking_events == 2


@pytest.mark.parametrize(
    ("status", "visibility", "ended", "is_template"),
    [
        ("open", Event.Visibility.PUBLIC, True, False),
        ("closed", Event.Visibility.MEMBERS_ONLY, True, False),
        ("draft", Event.Visibility.PUBLIC, False, False),
        ("cancelled", Event.Visibility.PUBLIC, False, False),
        ("open", Event.Visibility.STAFF_ONLY, False, False),
        ("draft", Event.Visibility.PUBLIC, False, True),  # templates must be draft (DB constraint)
    ],
    ids=["ended-public", "ended-members-only", "draft", "cancelled", "staff-only", "template-draft"],
)
def test_lowering_not_blocked_by_non_blocking_events(
    organization: Organization,
    status: str,
    visibility: str,
    ended: bool,
    is_template: bool,
) -> None:
    _make_event(organization, status=status, visibility=visibility, ended=ended, is_template=is_template)

    check_org_lowering(organization, Visibility.STAFF_ONLY)


def test_lowering_ignores_events_of_another_org(
    organization: Organization,
    other_organization: Organization,
) -> None:
    _make_event(other_organization, status="open", visibility=Event.Visibility.PUBLIC)

    check_org_lowering(organization, Visibility.STAFF_ONLY)


def test_ensure_raise_changes_the_org_etag(organization: Organization) -> None:
    """Raising the org writes ``updated_at``, so an editor holding the old ETag gets a 412."""
    _set_visibility(organization, Visibility.STAFF_ONLY)
    Organization.objects.filter(pk=organization.pk).update(updated_at=timezone.now() - timedelta(hours=1))
    organization.refresh_from_db()
    before_etag = etag_for(organization)

    ensure_org_visibility(
        lock_organization(organization.pk),
        before=None,
        after=Visibility.UNLISTED,
        requested=Visibility.PUBLIC,
        can_change_org=True,
    )

    organization.refresh_from_db()
    assert organization.visibility == Visibility.PUBLIC
    assert etag_for(organization) != before_etag
