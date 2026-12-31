"""Cache headers for responses that must not stay in a cache."""

import functools
import typing as t

from django.http import HttpRequest, HttpResponseBase


def no_store(view: t.Callable[..., HttpResponseBase]) -> t.Callable[..., HttpResponseBase]:
    """No cache keeps the answer. Use it with ``decorate_view``: it wraps the whole operation, so errors get it too."""

    @functools.wraps(view)
    def wrapped(request: HttpRequest, **kwargs: t.Any) -> HttpResponseBase:
        response = view(request, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    return wrapped
