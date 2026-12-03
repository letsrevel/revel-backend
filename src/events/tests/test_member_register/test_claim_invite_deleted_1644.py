"""An invite claim whose record or claimant was deleted after the lookup reads as "not found" (#1644).

``claim_invite`` answers ``None`` for that, which the controller maps to 404. ``link_record`` itself keeps
``DoesNotExist``: the ``auto_link_member_records`` task shares it.
"""

from unittest.mock import patch

import pytest

from accounts.models import RevelUser
from events.models import MembershipRecord
from events.service import member_register_linking as linking
from events.tests.test_member_register.conftest import RecordFactory

pytestmark = pytest.mark.django_db


def test_a_record_deleted_before_the_locked_claim_reads_as_not_found(
    make_record: RecordFactory, claimant: RevelUser
) -> None:
    record = make_record(invite_token="tok-1644")
    with patch.object(linking, "get_record_for_invite_token", return_value=record):
        MembershipRecord.objects.filter(pk=record.pk).delete()

        assert linking.claim_invite("tok-1644", claimant) is None


def test_a_claimant_deleted_before_the_locked_claim_reads_as_not_found(
    make_record: RecordFactory, claimant: RevelUser
) -> None:
    make_record(invite_token="tok-1644")
    stale = RevelUser.objects.get(pk=claimant.pk)
    RevelUser.objects.filter(pk=claimant.pk).delete()

    assert linking.claim_invite("tok-1644", stale) is None


def test_link_record_keeps_does_not_exist_for_the_task(make_record: RecordFactory, claimant: RevelUser) -> None:
    record = make_record(invite_token="tok-1644")
    MembershipRecord.objects.filter(pk=record.pk).delete()

    with pytest.raises(MembershipRecord.DoesNotExist):
        linking.link_record(record, claimant, token="tok-1644")
