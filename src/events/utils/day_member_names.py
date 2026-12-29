"""Which text is a person's name (#2072).

The name of the person and of the buyer go into an email, so nothing that a mail client shows as a link and
no control or bidi character is accepted. Pure utility: no DB access, no imports from services.
"""

import re
import unicodedata

from django.utils.translation import gettext_lazy as _

MAX_PERSON_NAME_LENGTH = 100
_PUNCTUATION = frozenset(" .'’-")
# Mail clients make a link of a dot that 2 or more letters or marks follow ("x.com"). "J.R. Smith" has none.
# It is searched after the character check, so what is not punctuation is a letter or a mark.
_LOOKS_LIKE_A_LINK = re.compile(r"\.[^ .'’-]{2}")


def clean_person_name(name: str) -> str:
    """Check a person's name and normalize it.

    Args:
        name: The text as typed.

    Returns:
        The name in NFC, with single spaces and no space at the ends.

    Raises:
        ValueError: With a translated message, when the text is not a name.
    """
    spaced = "".join(" " if unicodedata.category(char) == "Zs" else char for char in name)
    cleaned = re.sub(" {2,}", " ", unicodedata.normalize("NFC", spaced)).strip(" ")
    categories = [unicodedata.category(char)[0] for char in cleaned]
    if "L" not in categories or any(
        cat not in "LM" and char not in _PUNCTUATION for char, cat in zip(cleaned, categories)
    ):
        raise ValueError(str(_("Enter a name: letters, spaces, periods, apostrophes and hyphens only.")))
    if _LOOKS_LIKE_A_LINK.search(cleaned):
        raise ValueError(str(_("Put a space after each period, for example “J. Smith”.")))
    if len(cleaned) > MAX_PERSON_NAME_LENGTH:
        raise ValueError(str(_("The name is too long.")))
    return cleaned


def safe_person_name(name: str) -> str:
    """The cleaned name, or "" when the text is not a name (for the buyer's name in the email)."""
    try:
        return clean_person_name(name)
    except ValueError:
        return ""
