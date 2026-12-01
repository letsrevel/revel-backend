"""Delivery engine."""

from uuid import UUID


def drain_destination(destination_id: UUID) -> int:
    """Send the due deliveries of one destination.

    Implemented in T4.
    """
    raise NotImplementedError
