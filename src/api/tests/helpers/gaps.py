"""Rules that are decided but not built yet."""

import pytest


class NotBuiltYet(AssertionError):
    """Raised only by the check of the rule itself, so a broken set-up never counts as the known gap."""


not_built_yet = pytest.mark.xfail(strict=True, raises=NotBuiltYet, reason="decided 2026-12-27, not built yet")


def expect_when_built(holds: bool, rule: str) -> None:
    """The last line of a :data:`not_built_yet` test."""
    if not holds:
        raise NotBuiltYet(rule)
