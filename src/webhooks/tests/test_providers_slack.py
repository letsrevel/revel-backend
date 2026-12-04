"""Tests for the Slack provider."""

import json
import re
import typing as t
import uuid

import httpx
import pytest

from webhooks.providers.registry import get_provider
from webhooks.providers.slack import PATH_PATTERN, SlackProvider
from webhooks.types import InvalidCredentialsError, Outcome, RenderedItem

URL = "https://hooks.slack.com/services/T0001/B0002/SECRETtoken1234"
provider = SlackProvider()


def _body(item: RenderedItem) -> dict[str, t.Any]:
    (req,) = provider.build_requests({"url": URL}, [(uuid.uuid4(), item)])
    return t.cast(dict[str, t.Any], json.loads(req.body))


def test_registered() -> None:
    assert isinstance(get_provider("slack"), SlackProvider)


@pytest.mark.parametrize("url", [URL, "https://HOOKS.slack.com:443/services/T1/B2/c3"])
def test_validate_accepts(url: str) -> None:
    out = provider.validate_credentials({"url": url})
    assert out["url"].startswith("https://hooks.slack.com/services/")


@pytest.mark.parametrize(
    "url",
    [
        None,
        123,
        "https://hooks.slack.com.evil.com/services/T1/B2/c3",
        "https://slack.com/services/T1/B2/c3",
        "https://evilhooks.slack.com/services/T1/B2/c3",
        "http://hooks.slack.com/services/T1/B2/c3",
        "https://hooks.slack.com:8443/services/T1/B2/c3",
        "https://user:pw@hooks.slack.com/services/T1/B2/c3",
        "https://hooks.slack.com/services/T1/B2/c3?x=1",
        "https://hooks.slack.com/services/T1/B2/c3#f",
        "https://hooks.slack.com/workflows/T1/B2/c3",
        "https://hooks.slack.com/services/T1/B2",
        "https://hooks.slack.com/services/T1/B2/c3/extra",
        "https://hooks.slack.com/services/T1/B2/c_3",
        "https://hooks.slack.com/services/T1/B2/c3 ",
    ],
)
def test_validate_rejects_without_leaking(url: object) -> None:
    with pytest.raises(InvalidCredentialsError) as exc:
        provider.validate_credentials({"url": url})
    assert "c3" not in str(exc.value) or url is None


def test_path_pattern_is_ascii_only() -> None:
    assert not PATH_PATTERN.fullmatch("/services/T1/B2/c٣")


def test_target_hint_hides_secret() -> None:
    hint = provider.target_hint({"url": URL})
    assert hint == "hooks.slack.com …1234"
    assert "SECRET" not in hint


def test_build_one_request_per_item_with_fixed_target() -> None:
    items = [(uuid.uuid4(), RenderedItem(title=f"t{i}", description="d")) for i in range(3)]
    reqs = provider.build_requests({"url": URL}, items)
    assert [r.delivery_ids for r in reqs] == [(d,) for d, _ in items]
    assert all(r.url == URL and r.allowed_hosts == {"hooks.slack.com"} and r.path_pattern for r in reqs)
    assert reqs[0].headers["Content-Type"] == "application/json"


def test_body_has_text_fallback_and_blocks() -> None:
    body = _body(RenderedItem(title="Title", description="Desc", url="https://x.test/a", fields=(("k", "v"),)))
    assert body["text"] == "Title\nDesc\n*k*: v"
    types = [b["type"] for b in body["blocks"]]
    assert types == ["header", "section", "section", "section"]
    assert "<https://x.test/a|Open>" in body["blocks"][-1]["text"]["text"]


def test_escapes_every_provided_string() -> None:
    body = _body(
        RenderedItem(
            title="<!channel> & <@U123>",
            description="<!here> <@U123|bob>",
            fields=(("<!everyone>", "a > b"),),
        )
    )
    # The header is plain_text, which Slack never parses for mentions; every mrkdwn string must be escaped.
    dumped = json.dumps(body["blocks"][1:]) + body["text"]
    for raw in ("<!channel>", "<!here>", "<@U123>", "<!everyone>", "<@U123|bob>"):
        assert raw not in dumped
    assert "&lt;!channel&gt; &amp; &lt;@U123&gt;" in body["text"]
    assert "a &gt; b" in dumped


def test_sections_disable_automatic_mention_parsing() -> None:
    item = RenderedItem(
        title="@channel", description="@here **x**", fields=(("@everyone", "v"),), url="https://x.test/a"
    )
    body = _body(item)
    sections = [b for b in body["blocks"] if b["type"] == "section"]
    assert len(sections) == 3
    assert all(s["text"]["verbatim"] is True for s in sections)
    assert "link_names" not in body and "parse" not in body
    assert "*x*" in sections[0]["text"]["text"]


def test_url_cannot_break_out_of_the_link() -> None:
    body = _body(RenderedItem(title="t", description="", url="https://x.test/a|b>c<d"))
    assert "<https://x.test/a%7Cb%3Ec%3Cd|Open>" == body["blocks"][-1]["text"]["text"]


def test_non_https_url_is_dropped() -> None:
    body = _body(RenderedItem(title="t", description="", url="javascript:alert(1)"))
    assert [b["type"] for b in body["blocks"]] == ["header"]


def test_limits() -> None:
    body = _body(RenderedItem(title="x" * 500, description="y" * 5000, fields=(("n", "z" * 5000),)))
    assert len(body["blocks"][0]["text"]["text"]) <= 150
    assert all(len(b["text"]["text"]) <= 3000 for b in body["blocks"])
    assert len(body["text"]) <= 3000


@pytest.mark.parametrize("pad", range(5))
def test_cut_never_splits_an_entity(pad: int) -> None:
    body = _body(RenderedItem(title="t", description="y" * (2995 + pad) + "&" * 10))
    texts = [body["blocks"][1]["text"]["text"], body["text"]]
    for text in texts:
        assert len(text) <= 3000
        assert re.search(r"&(?!amp;)", text) is None, text[-12:]


def test_empty_title_still_valid_header() -> None:
    assert _body(RenderedItem(title="", description=""))["blocks"][0]["text"]["text"].strip() == ""


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (200, Outcome.SUCCESS),
        (204, Outcome.SUCCESS),
        (403, Outcome.GONE),
        (404, Outcome.GONE),
        (410, Outcome.GONE),
        (400, Outcome.PERMANENT),
        (401, Outcome.PERMANENT),
        (500, Outcome.RETRY),
        (503, Outcome.RETRY),
        (302, Outcome.RETRY),
    ],
)
def test_classify(status: int, outcome: Outcome) -> None:
    assert provider.classify(status, httpx.Headers(), b"").outcome == outcome


def test_classify_rate_limited() -> None:
    res = provider.classify(429, httpx.Headers({"Retry-After": "7"}), b"")
    assert (res.outcome, res.retry_after) == (Outcome.RATE_LIMITED, 7.0)
    assert provider.classify(429, httpx.Headers(), b"").retry_after is None


def test_discord_bold_becomes_slack_bold() -> None:
    """Operator renderers are shared with Discord; ``**x**`` must reach Slack as ``*x*``."""
    body = _body(RenderedItem(title="t", description="New organization created: **Acme**."))
    assert body["blocks"][1]["text"]["text"] == "New organization created: *Acme*."
    assert "**" not in body["text"]


def test_escape_mrkdwn() -> None:
    from webhooks.providers.slack import escape_mrkdwn

    assert escape_mrkdwn("*a* _b_ ~c~ `d` plain") == "*​a*​ _​b_​ ~​c~​ `​d`​ plain"
    assert "*x*" not in _body(RenderedItem(title="t", description=f"**{escape_mrkdwn('**x**')}**"))["text"]


def test_escape_mrkdwn_stops_a_leading_block_quote() -> None:
    from webhooks.providers.slack import escape_mrkdwn

    assert escape_mrkdwn("> quoted\nline\n>also") == "​> quoted\nline\n​>also"
    assert escape_mrkdwn("a > b") == "a > b"
