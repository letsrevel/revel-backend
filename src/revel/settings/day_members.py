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
# Checkouts refused because of a person, per buyer (an anonymous one: per client address) in 24 h. It stops the
# testing of a list of addresses against the bans; a real buyer with one blocked friend needs one or two tries.
DAY_MEMBER_MAX_REFUSALS_DAILY = config("DAY_MEMBER_MAX_REFUSALS_DAILY", default=5, cast=int)
