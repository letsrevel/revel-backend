"""Limits of the admission questionnaires that guests answer without an account (#2118)."""

from decouple import config

GUEST_QUESTIONNAIRE_MAX_EMAILS_PER_ADDRESS_DAILY = config(
    "GUEST_QUESTIONNAIRE_MAX_EMAILS_PER_ADDRESS_DAILY", default=3, cast=int
)
