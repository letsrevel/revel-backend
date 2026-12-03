"""Fuzzy name matching between users and unlinked blacklist entries."""

from django.db.models import Q
from rapidfuzz import fuzz

from accounts.models import RevelUser
from events.models import Blacklist, Organization

# Default threshold for fuzzy name matching (0-100 scale)
# 85% provides a good balance between catching variations and avoiding false positives
DEFAULT_FUZZY_MATCH_THRESHOLD = 85


def _get_name_variants(
    first_name: str | None,
    last_name: str | None,
    preferred_name: str | None,
) -> list[str]:
    """Build list of name variants for fuzzy matching.

    Args:
        first_name: First name
        last_name: Last name
        preferred_name: Preferred/nick name

    Returns:
        List of lowercase name variants to match against
    """
    variants = []

    if first_name:
        variants.append(first_name.lower())
    if last_name:
        variants.append(last_name.lower())
    if preferred_name:
        variants.append(preferred_name.lower())
    if first_name and last_name:
        variants.append(f"{first_name} {last_name}".lower())

    return variants


def get_fuzzy_match_score(
    user: RevelUser, entry: Blacklist, threshold: int = DEFAULT_FUZZY_MATCH_THRESHOLD
) -> int | None:
    """Calculate fuzzy match score between user and blacklist entry.

    Cross-matches all name variants using rapidfuzz.

    Args:
        user: The user to check
        entry: The blacklist entry to match against
        threshold: Minimum score to consider a match (0-100)

    Returns:
        Highest match score if above threshold, None otherwise
    """
    user_variants = _get_name_variants(
        user.first_name,
        user.last_name,
        user.preferred_name,
    )

    blacklist_variants = _get_name_variants(
        entry.first_name,
        entry.last_name,
        entry.preferred_name,
    )

    if not user_variants or not blacklist_variants:
        return None

    best_score: float = 0.0
    for user_name in user_variants:
        for bl_name in blacklist_variants:
            score = fuzz.ratio(user_name, bl_name)
            best_score = max(best_score, score)

            # Early exit on perfect match
            if score == 100:
                return 100

    return int(best_score) if best_score >= threshold else None


def get_fuzzy_blacklist_matches(
    user: RevelUser,
    organization: Organization,
    threshold: int = DEFAULT_FUZZY_MATCH_THRESHOLD,
) -> list[tuple[Blacklist, int]]:
    """Get blacklist entries that fuzzy-match the user's name.

    Only checks unlinked entries (entries without a user FK).

    Args:
        user: The user to check
        organization: The organization to check against
        threshold: Minimum score to consider a match (0-100)

    Returns:
        List of (Blacklist, score) tuples, sorted by score descending
    """
    # Only check unlinked entries that have name fields
    entries = Blacklist.objects.filter(
        organization=organization,
        user__isnull=True,
    ).filter(Q(first_name__isnull=False) | Q(last_name__isnull=False) | Q(preferred_name__isnull=False))

    matches = [(entry, score) for entry in entries if (score := get_fuzzy_match_score(user, entry, threshold))]

    # Sort by score descending
    return sorted(matches, key=lambda x: x[1], reverse=True)
