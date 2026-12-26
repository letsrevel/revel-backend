"""Base mixins and shared utilities for event schemas."""

import re
import typing as t

from ninja import Schema
from pydantic import AnyUrl, Field, HttpUrl, ValidationError, field_validator

from common.schema import StrippedString
from events import models
from events.utils.brand_theme import BrandTheme, derive_brand_theme
from events.utils.branding import OrganizationBranding, parse_branding
from geo.models import City
from geo.schema import CitySchema


def get_image_field_url(obj: t.Any, field_name: str) -> str | None:
    """Get URL from an ImageField, handling empty/null values.

    Args:
        obj: Model instance.
        field_name: Name of the ImageField.

    Returns:
        URL string or None if field is empty.
    """
    field = getattr(obj, field_name, None)
    if field:
        return str(field.url)
    return None


class LogoCoverArtThumbnailMixin(Schema):
    """Mixin for resolving logo/cover_art thumbnail URLs.

    Adds URL fields for thumbnails of logo and cover_art.
    These are public (not protected) so no signing needed.

    Ninja resolves a schema again when a built one is nested in a response. The object is then
    the schema and not the model, so each resolver keeps the URL that the schema already has.
    """

    logo_thumbnail_url: str | None = None
    cover_art_thumbnail_url: str | None = None
    cover_art_social_url: str | None = None

    @staticmethod
    def resolve_logo_thumbnail_url(obj: t.Any) -> str | None:
        """Resolve logo thumbnail URL."""
        if isinstance(obj, LogoCoverArtThumbnailMixin):
            return obj.logo_thumbnail_url
        return get_image_field_url(obj, "logo_thumbnail")

    @staticmethod
    def resolve_cover_art_thumbnail_url(obj: t.Any) -> str | None:
        """Resolve cover art thumbnail URL."""
        if isinstance(obj, LogoCoverArtThumbnailMixin):
            return obj.cover_art_thumbnail_url
        return get_image_field_url(obj, "cover_art_thumbnail")

    @staticmethod
    def resolve_cover_art_social_url(obj: t.Any) -> str | None:
        """Resolve cover art social preview URL."""
        if isinstance(obj, LogoCoverArtThumbnailMixin):
            return obj.cover_art_social_url
        return get_image_field_url(obj, "cover_art_social")


class OrganizationBrandingMixin(Schema):
    """The organization's branding as stored plus the derived per-mode theme (#1149).

    ``brand_theme`` is ``None`` when the organization has no primary color. An invalid
    stored blob reads as empty branding rather than failing the request.
    """

    branding: OrganizationBranding
    brand_theme: BrandTheme | None = None

    @staticmethod
    def resolve_branding(obj: t.Any) -> OrganizationBranding:
        """Parse the stored blob tolerantly (invalid data yields empty branding)."""
        return parse_branding(obj.branding)

    @staticmethod
    def resolve_brand_theme(obj: t.Any) -> BrandTheme | None:
        """Derive light/dark palettes meeting WCAG contrast from the stored colors."""
        branding = parse_branding(obj.branding)
        return derive_brand_theme(branding.primary_color, branding.accent_color)


class CityBaseMixin(Schema):
    city_id: int | None = None

    @field_validator("city_id", mode="after")
    @classmethod
    def validate_city_exists(cls, v: int | None) -> int | None:
        """Validate that city exists."""
        if v is not None and not City.objects.filter(pk=v).exists():
            raise ValueError(f"City with ID {v} does not exist.")
        return v


class CityEditMixin(CityBaseMixin):
    address: StrippedString | None = None
    location_maps_url: HttpUrl | None = None
    location_maps_embed: StrippedString | None = None

    @field_validator("location_maps_embed", mode="after")
    @classmethod
    def extract_src_from_iframe(cls, v: str | None) -> str | None:
        """Extract src URL from iframe HTML, or pass through if already a URL.

        Users paste the full iframe from Google Maps share dialog.
        We extract and store just the src URL for cleaner data storage
        and frontend flexibility.

        Also accepts already-extracted URLs (for re-saving existing data).
        """
        if not v:
            return None
        # Already a URL (re-saving existing data) - pass through
        if v.startswith(("http://", "https://")):
            return v
        # Must be an iframe
        if not v.lower().startswith("<iframe"):
            raise ValueError("Must be an iframe element (paste the embed code from Google Maps)")
        match = re.search(r'src=["\']([^"\']+)["\']', v)
        if not match:
            raise ValueError("Could not extract src URL from iframe")
        return match.group(1)


class CustomDomainMixin(Schema):
    """Advertise the organization's active custom domain only while the platform kill switch is on.

    ``custom_domain_enabled`` is the platform-admin gate: when it is off, the hostname is withheld even
    though the denormalized column still holds it, so flipping the gate back on restores it. Both are
    plain columns, so this costs no queries.
    """

    custom_domain: str | None = None

    @staticmethod
    def resolve_custom_domain(obj: t.Any) -> str | None:
        """Return the active hostname only when custom domains are enabled for the organization."""
        return obj.custom_domain if obj.custom_domain_enabled else None


class CityRetrieveMixin(Schema):
    city: CitySchema | None = None
    address: str | None = None
    location_maps_url: str | None = None
    location_maps_embed: str | None = None


class TaggableSchemaMixin(Schema):
    tags: list[str] = Field(default_factory=list)

    @staticmethod
    def resolve_tags(obj: models.Event) -> list[str]:
        """Flattify tags."""
        if hasattr(obj, "prefetched_tagassignments"):
            return [ta.tag.name for ta in obj.prefetched_tagassignments]
        return [ta.tag.name for ta in obj.tags.all()]


# Social media URL field names
_SOCIAL_MEDIA_FIELDS = ("instagram_url", "facebook_url", "bluesky_url", "telegram_url")

# Social media platform URL patterns for validation
_SOCIAL_MEDIA_PATTERNS: dict[str, tuple[str, ...]] = {
    "instagram_url": ("instagram.com", "www.instagram.com"),
    "facebook_url": ("facebook.com", "www.facebook.com", "fb.com", "www.fb.com"),
    "bluesky_url": ("bsky.app", "bsky.social"),
    "telegram_url": ("t.me", "telegram.me", "telegram.dog"),
}


def _validate_social_media_url(url: str, field_name: str) -> None:
    """Validate that a URL matches the expected social media platform.

    Args:
        url: The URL to validate.
        field_name: The field name to look up allowed domains.

    Raises:
        ValueError: If the URL doesn't match the expected platform.
    """
    allowed_domains = _SOCIAL_MEDIA_PATTERNS.get(field_name, ())
    if not allowed_domains:
        return

    # Parse with the same parser the field's AnyUrl uses (WHATWG: `\` acts as `/`), so the host
    # checked here is the host that gets stored; urllib reads some backslash URLs differently.
    try:
        hostname = AnyUrl(url).host or ""
    except ValidationError as exc:
        raise ValueError(f"Invalid URL: {url}") from exc

    if hostname not in allowed_domains:
        platform_name = field_name.replace("_url", "").replace("_", " ").title()
        raise ValueError(
            f"URL must be a valid {platform_name} link. Got: url={url} | {hostname!r} not in {allowed_domains}"
        )


class SocialMediaSchemaRetrieveMixin(Schema):
    """Mixin for reading social media URL fields. No validation needed."""

    instagram_url: str | None = None
    facebook_url: str | None = None
    bluesky_url: str | None = None
    telegram_url: str | None = None


class SocialMediaSchemaEditMixin(Schema):
    """Mixin for editing social media URL fields with platform validation.

    - Automatically prepends https:// if no scheme is provided
    - Validates that each URL matches its expected platform domain
    """

    instagram_url: AnyUrl | None = None
    facebook_url: AnyUrl | None = None
    bluesky_url: AnyUrl | None = None
    telegram_url: AnyUrl | None = None

    @field_validator(*_SOCIAL_MEDIA_FIELDS, mode="before")
    @classmethod
    def validate_social_media_urls(cls, v: t.Any, info: t.Any) -> str | None:
        """Prepend https:// if needed and validate platform domain."""
        if not v or not isinstance(v, str):
            return None

        # Prepend https:// if no scheme provided
        url: str = v if v.startswith(("http://", "https://")) else f"https://{v}"

        # Validate platform domain
        _validate_social_media_url(url, info.field_name)
        return url
