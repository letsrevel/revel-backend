"""The public text of the access rules: one source file, read by topic."""

import json
from pathlib import Path

import pytest
from django.conf import settings
from django.test.client import Client
from django.urls import reverse

from events.service.access_rules import SOURCE, AccessRuleTopic
from mcp_server.budget import CAPS

pytestmark = pytest.mark.django_db


def test_without_a_topic_the_route_lists_the_topics_of_the_page(client: Client) -> None:
    response = client.get(reverse("api:access_rules"))

    assert response.status_code == 200
    topics = response.json()
    assert [row["topic"] for row in topics] == [topic.value for topic in AccessRuleTopic]
    assert all(row["title"] and row["text"] is None for row in topics)


@pytest.mark.parametrize("topic", AccessRuleTopic)
def test_a_topic_returns_its_whole_text(client: Client, topic: AccessRuleTopic) -> None:
    response = client.get(reverse("api:access_rules"), {"topic": topic.value})

    assert response.status_code == 200
    [row] = response.json()
    assert row["topic"] == topic.value
    # The text is the part of the page from this heading to the next one.
    source = SOURCE.read_text(encoding="utf-8")
    after = source.split(f"## {row['title']} {{#{topic.value}}}\n")[1]
    assert row["text"] == after.split("\n## ")[0].strip()
    assert "- " in row["text"]
    # An assistant gets the text uncut: it stays below the first cut of the MCP output budget.
    assert len(json.dumps(row["text"], ensure_ascii=False)) < CAPS[0]


def test_an_unknown_topic_is_refused(client: Client) -> None:
    assert client.get(reverse("api:access_rules"), {"topic": "nothing"}).status_code == 422


def test_the_docs_page_includes_the_same_file() -> None:
    root = Path(settings.BASE_DIR).parent
    page = (root / "docs/guides/access-rules.md").read_text(encoding="utf-8")
    assert f'--8<-- "{SOURCE.relative_to(root)}"' in page


def test_the_source_has_no_template_tags() -> None:
    """``makemessages`` reads ``.md`` files as templates."""
    source = SOURCE.read_text(encoding="utf-8")
    assert "{%" not in source and "{{" not in source
