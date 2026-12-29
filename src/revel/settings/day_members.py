"""Limits and retention of day memberships for other people (#2072)."""

from decouple import config

# The texts promise that the data of a person who did not check in is deleted within this time after the event
# ends, or after check-in closes if that is later.
DAY_MEMBER_RETENTION_HOURS = config("DAY_MEMBER_RETENTION_HOURS", default=48, cast=int)
# The clean-up deletes this much earlier, because it runs once an hour.
DAY_MEMBER_RETENTION_MARGIN_HOURS = config("DAY_MEMBER_RETENTION_MARGIN_HOURS", default=2, cast=int)
DAY_MEMBER_MAX_PERSONS_PER_TIER = config("DAY_MEMBER_MAX_PERSONS_PER_TIER", default=10, cast=int)  # per buyer
DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY = config("DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY", default=20, cast=int)
DAY_MEMBER_MAX_EMAILS_PER_ADDRESS_DAILY = config("DAY_MEMBER_MAX_EMAILS_PER_ADDRESS_DAILY", default=3, cast=int)
DAY_MEMBER_MAX_CHANGES_PER_TICKET = config("DAY_MEMBER_MAX_CHANGES_PER_TICKET", default=3, cast=int)
