"""The connector icon (#1761): ``serverInfo.icons`` points at real static files with fixed names."""

import typing as t

import pytest
from django.contrib.staticfiles import finders
from django.test import Client
from django.test.utils import override_settings
from PIL import Image

from mcp_server import views


@override_settings(BASE_URL="https://api.example.test/", STATIC_URL="static/")
def test_icon_urls_are_absolute_static_urls() -> None:
    assert [icon["src"] for icon in views._icons()] == [
        "https://api.example.test/static/mcp/revel-icon-512.png",
        "https://api.example.test/static/mcp/revel-icon-192.png",
        "https://api.example.test/static/mcp/revel-icon.svg",
    ]


@pytest.mark.parametrize(("path", "mime", "size"), views.ICONS)
def test_each_icon_is_a_static_file_of_its_declared_size(path: str, mime: str, size: str) -> None:
    # A fixed (unhashed) name: the static finders resolve it, and collectstatic keeps the original name next to
    # the hashed manifest copy, so WhiteNoise serves this URL in production too.
    found = finders.find(path)
    assert isinstance(found, str), path
    if mime == "image/png":
        with Image.open(found) as image:
            assert image.format == "PNG"
            assert f"{image.width}x{image.height}" == size
            # Full bleed: the corners are the brand gradient ends (#8C3CDD, #E6332A; +-2 for rasterizing), opaque.
            rgba = image.convert("RGBA")
            for corner, expected in (((0, 0), (140, 60, 221)), ((image.width - 1, image.height - 1), (230, 51, 42))):
                *rgb, alpha = t.cast(tuple[int, int, int, int], rgba.getpixel(corner))
                assert alpha == 255
                assert all(abs(got - want) <= 2 for got, want in zip(rgb, expected, strict=True)), (corner, rgb)
    else:
        assert size == "any"


@pytest.mark.django_db
def test_favicon_redirects_to_the_static_icon(client: Client) -> None:
    response = t.cast(t.Any, client.get("/favicon.ico"))
    assert response.status_code == 301
    assert response["Location"] == "/static/mcp/favicon.ico"
    assert finders.find("mcp/favicon.ico")
