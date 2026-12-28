"""Celery task that ends the RSVPs of banned people."""

from uuid import UUID

from celery import shared_task
from django.db import DatabaseError

from events.service.ban_rsvps import end_yes_rsvps


@shared_task(
    name="events.end_yes_rsvps_of_banned",
    autoretry_for=(DatabaseError,),
    retry_backoff=30,
    retry_backoff_max=600,
    max_retries=5,
)
def end_yes_rsvps_of_banned_task(
    organization_id: str, *, user_id: str | None = None, entry_id: str | None = None
) -> int:
    """Run ``ban_rsvps.end_yes_rsvps``. A database error (a lock or statement timeout) is retried."""
    return end_yes_rsvps(
        UUID(organization_id),
        user_id=UUID(user_id) if user_id else None,
        entry_id=UUID(entry_id) if entry_id else None,
    )
