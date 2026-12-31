"""Profile helpers: completeness, and the comparison of names."""

import typing as t
import unicodedata

if t.TYPE_CHECKING:
    from accounts.models import RevelUser


def normalized_name(name: str) -> str:
    """The form in which two names are compared: case, spacing and Unicode form do not count."""
    composed = unicodedata.normalize("NFC", " ".join(name.split()))  # first: case folding can split a letter
    return unicodedata.normalize("NFC", composed.casefold())


def missing_profile_fields(user: "RevelUser") -> list[str]:
    """Return the profile fields a user still needs for a complete profile.

    A complete profile has a profile picture, pronouns and at least one name.

    Args:
        user: The user to inspect.

    Returns:
        The missing field names, in this order: ``profile_picture``, ``pronouns``, ``name``.
        The list is empty when the profile is complete.
    """
    missing: list[str] = []
    if not user.profile_picture:
        missing.append("profile_picture")
    if not user.pronouns:
        missing.append("pronouns")
    if not (user.first_name or user.last_name or user.preferred_name):
        missing.append("name")
    return missing
