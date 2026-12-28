"""The access rules in plain words, read from ``events/access_rules.md``.

The docs site shows the same file as one page, so the API, the MCP tool and the docs cannot differ.
"""

import functools
import re
import typing as t
from enum import StrEnum
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "access_rules.md"

#: A topic starts at a heading with its anchor: ``## Title {#topic}``.
_HEADING = re.compile(r"^## (?P<title>.+) \{#(?P<topic>[a-z-]+)\}$", re.MULTILINE)


class AccessRuleTopic(StrEnum):
    """The topics of the access rules, in the order of the page."""

    EVENTS = "events"
    MEMBERS = "members"
    QUESTIONNAIRES = "questionnaires"
    INVITATIONS = "invitations"
    BANS = "bans"
    SALES = "sales"
    ENDED_EVENTS = "ended-events"
    STAFF = "staff"
    SERIES_PASSES = "series-passes"
    OTHER_WAYS_IN = "other-ways-in"


class AccessRules(t.NamedTuple):
    """The rules of one topic. ``text`` is Markdown."""

    topic: AccessRuleTopic
    title: str
    text: str | None


@functools.cache
def _load() -> dict[AccessRuleTopic, AccessRules]:
    source = SOURCE.read_text(encoding="utf-8")
    headings = list(_HEADING.finditer(source))
    ends = [heading.start() for heading in headings[1:]] + [len(source)]
    rules = [
        AccessRules(AccessRuleTopic(heading["topic"]), heading["title"], source[heading.end() : end].strip())
        for heading, end in zip(headings, ends, strict=True)
    ]
    return {rule.topic: rule for rule in rules}


def get_access_rules(topic: AccessRuleTopic | None = None) -> list[AccessRules]:
    """Return one topic with its text, or every topic without text."""
    rules = _load()
    if topic is not None:
        return [rules[topic]]
    return [rule._replace(text=None) for rule in rules.values()]
