"""Owner review after an ownership transfer (#1747): one rule, shared by the services, the schema and the admin.

Only model fields are read here, so the schema can import it without a cycle through the services.
"""

from webhooks.models import Destination

REASON_OWNERSHIP_TRANSFER = "disabled after an ownership transfer"


def under_owner_review(destination: Destination) -> bool:
    """Return True if an ownership transfer holds the (disabled) destination for the new owner's review.

    The marker is the main signal. The reason alone also counts: it covers a row that a v3.9.0 process wrote during a
    rolling deploy or after an image-only rollback (that release knows no marker). An enabled row is never under review.
    """
    # ponytail/expand-contract: the reason-only check covers rows a v3.9.0 process wrote during a rolling deploy
    # or after an image-only rollback (it knows no marker). Remove it one release after this ships. The same window can
    # leave a stale marker on a row that v3.9.0 enabled and then disabled again: that row reads as under review
    # (fails closed: only the owner can enable it) until the owner enables it once.
    return not destination.enabled and (
        destination.owner_review_required or destination.disabled_reason == REASON_OWNERSHIP_TRANSFER
    )
