"""The block for outside calls refuses a call that nothing fakes, also when the code hides the error."""

import socket
import typing as t
from pathlib import Path

import httpx
import pytest

from api.tests.helpers.outside import NotFakedError, outside_world


@pytest.mark.parametrize(
    "attempt",
    [
        lambda: socket.create_connection(("service.example.com", 443)),
        lambda: httpx.post("https://service.example.com/"),
        lambda: httpx.Client().get("https://service.example.com/"),
    ],
    ids=["socket", "httpx-function", "httpx-client"],
)
def test_a_swallowed_outside_call_still_fails_the_test(
    settings: t.Any, tmp_path: Path, attempt: t.Callable[[], t.Any]
) -> None:
    with pytest.raises(pytest.fail.Exception, match="service.example.com"):
        with outside_world(settings, tmp_path):
            with pytest.raises(NotFakedError):
                attempt()
