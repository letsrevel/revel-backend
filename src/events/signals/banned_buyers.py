"""Receivers that end the open checkouts of a person who is blacklisted or set to BANNED."""

import typing as t

from django.db.models.signals import post_save
from django.dispatch import receiver

from events.models import Blacklist, OrganizationMember
from events.service.banned_buyers import queue_checkout_expiry
from events.utils.membership_access import is_banned_status


@receiver(post_save, sender=Blacklist)
def expire_checkouts_after_blacklist_entry(
    sender: type[Blacklist], instance: Blacklist, created: bool, **kwargs: t.Any
) -> None:
    """A new blacklist entry: expire the open checkouts of the people it matches."""
    if created:
        queue_checkout_expiry(instance.organization_id)


@receiver(post_save, sender=OrganizationMember)
def expire_checkouts_after_member_ban(
    sender: type[OrganizationMember], instance: OrganizationMember, **kwargs: t.Any
) -> None:
    """A member saved as BANNED: expire their open checkouts."""
    if is_banned_status(instance.status):
        queue_checkout_expiry(instance.organization_id)
