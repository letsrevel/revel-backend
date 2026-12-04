"""Provider lookup by key."""

from webhooks.providers.base import Provider
from webhooks.providers.discord import DiscordProvider
from webhooks.providers.generic import GenericProvider
from webhooks.providers.pushover import PushoverProvider
from webhooks.providers.slack import SlackProvider

PROVIDERS: dict[str, Provider] = {
    p.key: p for p in (DiscordProvider(), GenericProvider(), PushoverProvider(), SlackProvider())
}


def get_provider(key: str) -> Provider:
    """Return the provider for ``key``.

    Raises:
        ValueError: The key is unknown.
    """
    try:
        return PROVIDERS[key]
    except KeyError:
        raise ValueError(f"Unknown webhook provider: {key!r}") from None
