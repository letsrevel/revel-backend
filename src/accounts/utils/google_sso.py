"""Pre-validate callback for the admin Google sign-in (django-google-sso)."""

import typing as t

from django.db.models import Q
from django.http import HttpRequest

from accounts.models import RevelUser


def staff_only(google_user_info: dict[str, t.Any], request: HttpRequest) -> bool:
    """Admit only an existing, active staff or superuser account with a verified Google email.

    Google's v2 userinfo names the flag ``verified_email``. The OIDC name ``email_verified`` is accepted too.

    Args:
        google_user_info: The userinfo dict that Google returned.
        request: The callback request. Not used.

    Returns:
        True when the sign-in may go on.
    """
    email = google_user_info.get("email")
    if not email or not (google_user_info.get("verified_email") or google_user_info.get("email_verified")):
        return False
    return RevelUser.objects.filter(
        Q(is_staff=True) | Q(is_superuser=True), email__iexact=email, is_active=True
    ).exists()
