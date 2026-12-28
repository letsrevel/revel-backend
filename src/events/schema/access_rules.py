"""Schema for the access rules in plain words."""

from ninja import Schema

from events.service.access_rules import AccessRuleTopic


class AccessRulesSchema(Schema):
    """The rules of one topic. ``text`` is Markdown, and null in the list of topics."""

    topic: AccessRuleTopic
    title: str
    text: str | None = None
