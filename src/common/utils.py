import functools
import mimetypes
import typing as t
from email.utils import make_msgid, parseaddr
from io import BytesIO

import structlog
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files import File
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.db import IntegrityError, models, transaction
from django.db.models.fields.files import FieldFile
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.template import Context
from django.template.loader import get_template
from django.utils.translation import gettext_lazy as _
from PIL import Image
from pydantic import BaseModel

from common.concurrency import check_if_match
from common.fields import MAX_IMAGE_PIXELS

logger = structlog.get_logger(__name__)

# ``Image.info`` keys that carry metadata (EXIF incl. GPS, XMP, JPEG comments). Pillow's
# built-in encoders only write what is passed to ``save()``, but plugins such as
# pillow-heif copy ``info`` wholesale into the output, so the keys must be dropped from
# the source image itself rather than merely left out of the ``save()`` call.
_METADATA_INFO_KEYS = ("exif", "xmp", "XML:com.adobe.xmp", "Raw profile type exif", "comment")

# TIFF IFD tags carrying metadata: XMP, IPTC-NAA, Photoshop image resources.
_TIFF_METADATA_TAGS = (700, 33723, 34377)


def strip_exif(image_file: File) -> InMemoryUploadedFile:  # type: ignore[type-arg]
    """Strip EXIF data from a Django File or InMemoryUploadedFile.

    Raises:
        ValidationError: If the image exceeds ``MAX_IMAGE_PIXELS``. Checked from the
            header before any pixel is decoded, so every image path is bounded here —
            including ones (questionnaire uploads) that skip ``validate_image_file``.
    """
    try:
        image = Image.open(image_file)
    except Image.DecompressionBombError:
        raise ValidationError(str(_("Image must be under {} megapixels.")).format(MAX_IMAGE_PIXELS // 1_000_000))
    # Image.open is lazy: width/height come from the header, so this bounds the raster
    # before the save below decodes it (memory-DoS guard).
    if image.width * image.height > MAX_IMAGE_PIXELS:
        raise ValidationError(str(_("Image must be under {} megapixels.")).format(MAX_IMAGE_PIXELS // 1_000_000))
    _format = image.format or "JPEG"

    output = BytesIO()
    # Drop the metadata from ``info`` and re-save the same image object. This strips
    # EXIF for every registered encoder without materializing the decoded raster an
    # extra ~3x (Image.frombytes on tobytes()) — a memory-DoS guard for large images.
    for key in _METADATA_INFO_KEYS:
        image.info.pop(key, None)
    # TIFF keeps XMP / IPTC / Photoshop blocks in IFD tags that Pillow re-writes on save.
    for tag in _TIFF_METADATA_TAGS:
        for ifd in (getattr(image, "tag_v2", None), getattr(image, "tag", None)):
            if ifd is not None and tag in ifd:
                del ifd[tag]
    image.save(output, format=_format)
    output.seek(0)

    # Try to infer some optional fields
    field_name = getattr(image_file, "field_name", "image")
    name = getattr(image_file, "name", "image.jpg")
    content_type = getattr(image_file, "content_type", "image/jpeg")

    return InMemoryUploadedFile(
        output,
        field_name=field_name,
        name=name,
        content_type=content_type,
        size=output.getbuffer().nbytes,
        charset=None,
    )


def assert_image_equal(actual_bytes: bytes, expected_bytes: bytes) -> None:
    """Assert that two images are visually identical by comparing pixel data.

    Args:
        actual_bytes: The saved image bytes (e.g. from .read())
        expected_bytes: The original image bytes (e.g. uploaded or fixture)
    """
    img1 = Image.open(BytesIO(actual_bytes)).convert("RGB")
    img2 = Image.open(BytesIO(expected_bytes)).convert("RGB")

    assert img1.size == img2.size, f"Image size mismatch: {img1.size} vs {img2.size}"

    assert img1.tobytes() == img2.tobytes(), "Image pixel data mismatch"


T = t.TypeVar("T", bound=models.Model)


def get_or_create_with_race_protection(
    model: type[T],
    lookup_filter: models.Q,
    defaults: dict[str, t.Any],
) -> tuple[T, bool]:
    """Get or create a model instance with protection against race conditions.

    Attempts to retrieve an instance matching the lookup filter. If not found,
    creates one using the defaults. A concurrent create that wins the race is
    handled by retrying the lookup. The race surfaces as either ``IntegrityError``
    (unique violation at INSERT) or ``ValidationError`` (``TimeStampedModel.save``
    runs ``full_clean``, so ``validate_constraints`` raises when the racing row was
    already committed before our insert); both are caught. A ``ValidationError``
    that is *not* a uniqueness race (no matching row appears) is re-raised.

    Args:
        model: The Django model class
        lookup_filter: Q object for filtering the lookup
        defaults: Dictionary of field values for creating the instance

    Returns:
        Tuple of (instance, created) where created is True if the instance was created

    Example:
        food_item, created = get_or_create_with_race_protection(
            FoodItem,
            Q(name__iexact="peanuts"),
            {"name": "Peanuts"}
        )
    """
    manager: models.Manager[T] = getattr(model, "objects")
    instance = manager.filter(lookup_filter).first()
    if instance:
        return instance, False

    try:
        with transaction.atomic():
            return manager.create(**defaults), True
    except IntegrityError, ValidationError:
        # Race condition: another request created the row between our check and
        # create. Depending on timing this raises IntegrityError (INSERT) or
        # ValidationError (full_clean's validate_constraints, when the racing row
        # is already committed). Re-fetch to return the winner.
        instance = manager.filter(lookup_filter).first()
        if not instance:
            # Not a uniqueness race (e.g. a genuine validation error): re-raise.
            raise
        return instance, False


def update_or_create_with_race_protection(
    model: type[T],
    lookup: dict[str, t.Any],
    defaults: dict[str, t.Any],
) -> tuple[T, bool]:
    """``update_or_create`` that survives a lost creation race.

    Django's own ``update_or_create`` recovers from an ``IntegrityError`` at INSERT,
    but **not** from the ``ValidationError`` that ``TimeStampedModel.save``'s
    ``full_clean`` raises (``validate_constraints``) when a racing row was already
    committed before our insert. This wrapper catches both, re-fetches the winner,
    applies ``defaults`` to it and saves — so the caller always gets the row in the
    state it asked for. A ``ValidationError`` that is *not* a uniqueness race (no
    matching row appears) is re-raised, and re-applying ``defaults`` to the winner
    re-raises a genuine model-level validation error rather than hiding it.

    Unlike :func:`get_or_create_with_race_protection` the lookup is a kwargs dict,
    not a ``Q``: the same keys identify the row *and* seed the created one.

    Args:
        model: The Django model class
        lookup: Field lookups identifying the row (also used as create kwargs)
        defaults: Field values to set on both the update and the create path

    Returns:
        Tuple of (instance, created) where created is True if the instance was created
    """
    manager: models.Manager[T] = getattr(model, "objects")
    try:
        with transaction.atomic():
            return manager.update_or_create(**lookup, defaults=defaults)
    except IntegrityError, ValidationError:
        instance = manager.filter(**lookup).first()
        if not instance:
            # Not a uniqueness race (e.g. a genuine validation error): re-raise.
            raise
        for field, value in defaults.items():
            setattr(instance, field, value)
        instance.save()
        return instance, False


@transaction.atomic
def update_db_instance(
    instance: T,
    payload: BaseModel | None = None,
    *,
    exclude_unset: bool = True,
    exclude_defaults: bool = False,
    exclude: set[str] | None = None,
    if_match: str | None = None,
    **kwargs: t.Any,
) -> T:
    """Updates a DB instance given a Pydantic payload, safely within a select_for_update lock.

    Args:
        instance: The row to update. The function locks and re-fetches it.
        payload: The fields to write.
        exclude_unset: Skip the payload fields that the client did not send.
        exclude_defaults: Skip the payload fields that have their default value.
        exclude: Payload fields to skip.
        if_match: The ``If-Match`` header value. It is compared with the locked row before any write.
            ``None`` or an empty value skips the check. A mismatch raises ``PreconditionFailedError`` (#1777).
        **kwargs: Extra field values to write.
    """
    # A concurrent delete since the caller loaded the row is a 404, not a 500 (#1644).
    instance = get_object_or_404(instance.__class__.objects.select_for_update(), pk=instance.pk)  # type: ignore[attr-defined]
    check_if_match(instance, if_match)
    data = (
        payload.model_dump(exclude_unset=exclude_unset, exclude_defaults=exclude_defaults, exclude=exclude)
        if payload
        else {}
    )
    data.update(**kwargs)
    for key, value in data.items():
        setattr(instance, key, value)
    instance.save()
    return instance


@functools.lru_cache(maxsize=1)
def _placeholder_png_bytes() -> bytes:
    """A neutral 150x150 solid-gray PNG, generated once per process."""
    buffer = BytesIO()
    Image.new("RGB", (150, 150), (203, 213, 225)).save(buffer, format="PNG")
    return buffer.getvalue()


def serve_image_or_placeholder(*file_fields: FieldFile | None) -> HttpResponse:
    """Serve the first readable image field's bytes, or a neutral placeholder.

    Backs stable image URLs embedded in external artifacts (e.g. Google
    Wallet save links in old emails): uploads delete the replaced file from
    storage, so these URLs must degrade — never error — when a file was
    replaced, removed, or never set. Candidates are tried in order (e.g.
    thumbnail, then original) so a broken optimized variant falls back to
    the original rather than the placeholder (same contract as
    ``wallet.apple.images.resolve_cover_art``, #358).

    Args:
        file_fields: Django FileField/ImageField values, best first; falsy
            entries are skipped.

    Returns:
        A cacheable image response.
    """
    body = _placeholder_png_bytes()
    content_type = "image/png"
    for file_field in file_fields:
        if not file_field:
            continue
        try:
            with file_field.open("rb") as f:
                body = f.read()
            content_type = mimetypes.guess_type(file_field.name or "")[0] or "application/octet-stream"
            break
        except OSError, ValueError:
            continue
    response = HttpResponse(body, content_type=content_type)
    response["Cache-Control"] = "public, max-age=3600"
    return response


def apex_email_domain() -> str:
    """Return the domain of ``settings.DEFAULT_FROM_EMAIL`` (read at call time).

    Returns:
        The lowercased domain part, e.g. ``letsrevel.io``.
    """
    return parseaddr(settings.DEFAULT_FROM_EMAIL)[1].rpartition("@")[2].lower()


def org_email_domain() -> str:
    """Return the domain for org-sent mail: ``ORG_EMAIL_DOMAIN``, else the apex domain.

    Returns:
        The domain used for ``<slug>@<domain>`` org sender addresses.
    """
    return t.cast(str, settings.ORG_EMAIL_DOMAIN) or apex_email_domain()


def with_message_id(headers: dict[str, str] | None, from_email: str) -> dict[str, str]:
    """Return ``headers`` plus a ``Message-ID`` on the sender's domain, unless one is already set.

    Django's default Message-ID uses the host's FQDN (the container name); a domain matching
    the From address is a better deliverability signal (#1037).

    Args:
        headers: Caller-supplied extra headers (not mutated).
        from_email: The From address actually used (``"Name <a@b>"`` or ``"a@b"``).

    Returns:
        A new headers dict with a ``Message-ID`` header.
    """
    result = dict(headers or {})
    if not any(key.lower() == "message-id" for key in result):
        domain = parseaddr(from_email)[1].rpartition("@")[2].lower() or apex_email_domain()
        result["Message-ID"] = make_msgid(domain=domain)
    return result


# RFC 2142 / role mailboxes an org slug must never impersonate on our domain.
RESERVED_MAILBOX_LOCAL_PARTS = frozenset(
    {
        "abuse",
        "postmaster",
        "hostmaster",
        "webmaster",
        "security",
        "noreply",
        "no-reply",
        "support",
        "admin",
        "root",
        "mailer-daemon",
        "info",
        "billing",
        "revel",
    }
)


def is_reserved_mailbox(local_part: str) -> bool:
    """Whether an org slug would impersonate a role mailbox (RFC 2142) if used as a local part.

    Args:
        local_part: The candidate local part (an organization slug).

    Returns:
        True if it must not be used as a sender local part on our domains.
    """
    return local_part.lower() in RESERVED_MAILBOX_LOCAL_PARTS


def render_plain_text(template_name: str, context: dict[str, t.Any] | None = None) -> str:
    """Render a plain-text template (email body/subject) with autoescape off.

    ``render_to_string`` HTML-escapes variables, so names such as ``Rock & Roll`` or
    ``O'Brien`` would reach plain-text email parts as ``&amp;`` / ``&#x27;``. Plain text
    is not an HTML context; HTML parts keep using ``render_to_string`` and stay escaped.
    """
    template = t.cast(t.Any, get_template(template_name)).template  # django backend wrapper -> django.template.Template
    return str(template.render(Context(context or {}, autoescape=False)))


def on_commit_independent(callback: t.Callable[[], object], failure_event: str, **log_ids: str) -> None:
    """Run ``callback`` at commit, independent of the other commit callbacks.

    A failure is logged at ERROR as ``failure_event`` with ``log_ids`` and does not raise, so the
    commit callbacks after it still run. Outside an atomic block the callback runs at once, and a
    failure is logged the same way. The wrapper is a named function because Django's robust
    handling logs ``__qualname__``, which a ``partial`` does not have.

    Args:
        callback: The work to do after commit.
        failure_event: The log event name for a failure.
        **log_ids: The ids to log with a failure (for example, ``event_id``).
    """

    def run_independently() -> None:
        try:
            callback()
        except Exception:
            logger.error(failure_event, exc_info=True, **log_ids)

    # The wrapper logs its own failure; robust is a backstop so one callback can never skip the others.
    transaction.on_commit(run_independently, robust=True)
