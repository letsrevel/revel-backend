"""Revival takes the register transfer lock before the subscription row (#1950)."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from events.models import MembershipSubscription
from events.service.subscription import lifecycle as subscription_lifecycle
from events.service.subscription.lifecycle import InitialPayment


@pytest.mark.django_db
def test_revive_takes_the_advisory_lock_before_the_subscription_row_lock(
    expired_sub: MembershipSubscription, payload: InitialPayment
) -> None:
    """Finding 3: without it a concurrent register transfer trips the one-live-subscription index (500)."""
    with CaptureQueriesContext(connection) as ctx:
        subscription_lifecycle.revive_subscription(expired_sub, initial_payment=payload)
    sqls = [q["sql"] for q in ctx.captured_queries]
    advisory = next(i for i, s in enumerate(sqls) if "pg_advisory_xact_lock(7314004" in s)
    row = next(i for i, s in enumerate(sqls) if 'FROM "events_membershipsubscription"' in s and "FOR UPDATE" in s)
    assert advisory < row
