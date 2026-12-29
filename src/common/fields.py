"""Custom Django fields for Revel.

This module provides custom field types with built-in sanitization and security features.
"""

from __future__ import annotations

import os
import typing as t
import uuid

from django.apps import apps as global_apps
from django.contrib.gis.db import models
from django.core.exceptions import ValidationError
from django.core.files.base import File
from django.core.files.images import get_image_dimensions
from django.utils.translation import gettext_lazy as _
from PIL import Image

from common.sanitizers import render_markdown, sanitize_html, sanitize_markdown
from common.signing import PROTECTED_PATH_PREFIX

# Backstop against decompression-bomb DoS. Pillow only *warns* (DecompressionBombWarning)
# above this pixel count and refuses to decode (DecompressionBombError) above twice it.
# The real bound is the MAX_IMAGE_PIXELS budget below, enforced from the header — before
# any pixel is decoded — on every image path (validate_image_file and strip_exif).
Image.MAX_IMAGE_PIXELS = 64_000_000

# Sanitizers live in common/sanitizers.py; re-exported here for backward-compatible imports.
__all__ = [
    "PROTECTED_PREFIX",
    "MarkdownField",
    "ProtectedFileField",
    "ProtectedImageField",
    "ProtectedUploadTo",
    "get_markdown_field_registry",
    "get_markdown_json_list_registry",
    "random_image_name",
    "register_markdown_json_list",
    "render_markdown",
    "sanitize_html",
    "sanitize_markdown",
    "validate_image_file",
]

# ---- Image Validation Constants ----

ALLOWED_IMAGE_EXTENSIONS: list[str] = ["jpg", "jpeg", "png", "gif", "webp", "heic", "heif"]
MAX_IMAGE_SIZE_BYTES: int = 10 * 1024 * 1024  # 10MB
MAX_IMAGE_PIXELS: int = 50_000_000  # 50 megapixels — bound on decoded raster size (memory-DoS guard)


def random_image_name(filename: str) -> str:
    """A random file name for an uploaded image: ``<uuid4>.<extension>`` (#1547).

    The client's file name can hold a person's name, and the stored path is visible in media URLs; a reused path
    can also serve new bytes under a cached URL. The extension is the lower-cased suffix of the client's name when
    it is an allowed image extension (the extension validator refuses any other before the save), else none.
    """
    suffix = os.path.splitext(filename)[1].lower().lstrip(".")
    return f"{uuid.uuid4().hex}.{suffix}" if suffix in ALLOWED_IMAGE_EXTENSIONS else uuid.uuid4().hex


def validate_image_file(file: File[bytes]) -> None:
    """Validate an uploaded image file size, dimensions, and format.

    A file that is already in storage (a committed ``FieldFile``) was validated at its upload, so it is not
    read again: that read costs a storage round trip on every save, and it fails when the file is missing
    (#1563). A new upload, or a plain ``UploadedFile``, is always validated. This trusts every committed
    file, also a storage path assigned as a string, so write images only through
    ``common.service.upload_service.safe_save_uploaded_file``, and never assign a path that a caller chose.

    Args:
        file: The uploaded file to validate.

    Raises:
        ValidationError: If the file exceeds the maximum size, exceeds the
            maximum pixel budget, or is not a valid image.
    """
    if getattr(file, "_committed", False):
        return
    if file.size > MAX_IMAGE_SIZE_BYTES:
        raise ValidationError(str(_("Image must be under {}MB.")).format(MAX_IMAGE_SIZE_BYTES // (1024 * 1024)))
    try:
        dimensions = get_image_dimensions(file)
    except Exception:
        raise ValidationError(str(_("File is not a valid image.")))
    # No dimensions: Pillow cannot read the header, so the bytes are not an image of an allowed format (#1573).
    # Every format in ALLOWED_IMAGE_EXTENSIONS (HEIC and HEIF through pillow_heif) gives its dimensions here.
    width, height = dimensions if dimensions else (None, None)
    if width is None or height is None:
        raise ValidationError(str(_("File is not a valid image.")))
    # A tiny-on-disk image can still decode to a huge raster (e.g. 8000x8000),
    # exhausting worker memory downstream (EXIF strip, thumbnails). Bound the
    # pixel count read from the header, without decoding pixels.
    if width * height > MAX_IMAGE_PIXELS:
        raise ValidationError(str(_("Image must be under {} megapixels.")).format(MAX_IMAGE_PIXELS // 1_000_000))


# ---- Protected File Fields ----
# These fields enforce the protected/ prefix for files requiring signed URL access.
# See common/signing.py and docs/PROTECTED_FILES_CADDY.md for details.

# Re-export for backward compatibility and cleaner imports
PROTECTED_PREFIX = PROTECTED_PATH_PREFIX


UploadToCallable = t.Callable[[t.Any, str], str]


def _ensure_protected_prefix(upload_to: str | UploadToCallable) -> str | UploadToCallable:
    """Ensure upload_to has the protected/ prefix.

    This helper normalizes the upload_to parameter for protected file fields:
    - String paths get the prefix added if not already present
    - Callables are wrapped in ProtectedUploadTo to add the prefix at runtime

    Args:
        upload_to: The original upload_to value (string path or callable).

    Returns:
        The normalized upload_to with protected/ prefix guaranteed.
    """
    if callable(upload_to):
        return ProtectedUploadTo(upload_to)
    if not upload_to.startswith(PROTECTED_PREFIX):
        return f"{PROTECTED_PREFIX}{upload_to}"
    return upload_to


class ProtectedUploadTo:
    """A serializable callable that wraps another upload_to and adds protected/ prefix.

    Django migrations need to serialize upload_to callables. This class is
    serializable via its deconstruct() method, unlike inner functions.
    """

    wrapped: UploadToCallable

    def __init__(self, wrapped: UploadToCallable) -> None:
        """Initialize with a wrapped upload_to callable.

        Args:
            wrapped: The original upload_to callable to wrap.
        """
        # Avoid double-wrapping if already a ProtectedUploadTo
        if isinstance(wrapped, ProtectedUploadTo):
            self.wrapped = wrapped.wrapped
        else:
            self.wrapped = wrapped

    def __call__(self, instance: t.Any, filename: str) -> str:
        """Generate the upload path with protected/ prefix.

        Args:
            instance: The model instance being saved.
            filename: The original filename.

        Returns:
            The path with protected/ prefix added if not already present.
        """
        path: str = self.wrapped(instance, filename)
        if not path.startswith(PROTECTED_PREFIX):
            return f"{PROTECTED_PREFIX}{path}"
        return path

    def deconstruct(self) -> tuple[str, tuple[t.Any, ...], dict[str, t.Any]]:
        """Return a 3-tuple for Django migration serialization."""
        return (
            f"{self.__class__.__module__}.{self.__class__.__qualname__}",
            (self.wrapped,),
            {},
        )


class ProtectedFileField(models.FileField):
    """A FileField that stores files in the protected/ directory.

    Files in protected/ paths require signed URLs for access, validated
    by Caddy's forward_auth directive calling Django's validation endpoint.

    The upload_to parameter is automatically prefixed with 'protected/' if not
    already present. This ensures files are stored in the correct location
    for the signed URL system.

    Usage:
        class MyModel(models.Model):
            # Simple: stores in protected/attachments/
            attachment = ProtectedFileField(upload_to="attachments")

            # With callable: prefix is added automatically
            document = ProtectedFileField(upload_to=my_upload_path_func)

    Note:
        If upload_to already starts with 'protected/', it won't be doubled.
    """

    def __init__(
        self,
        verbose_name: str | None = None,
        name: str | None = None,
        upload_to: str | UploadToCallable = "",
        **kwargs: t.Any,
    ) -> None:
        """Initialize the ProtectedFileField with automatic path prefixing.

        Args:
            verbose_name: Human-readable name for the field.
            name: The field name.
            upload_to: Directory or callable for upload path (protected/ prefix added).
            **kwargs: Additional arguments passed to FileField.
        """
        super().__init__(
            verbose_name=verbose_name,
            name=name,
            upload_to=_ensure_protected_prefix(upload_to),
            **kwargs,
        )


class ProtectedImageField(models.ImageField):
    """An ImageField that stores images in the protected/ directory.

    Similar to ProtectedFileField but for images. Files in protected/ paths
    require signed URLs for access.

    Usage:
        class MyModel(models.Model):
            # Stores in protected/profile-pics/
            profile_pic = ProtectedImageField(upload_to="profile-pics")

    Note:
        If upload_to already starts with 'protected/', it won't be doubled.
    """

    def __init__(
        self,
        verbose_name: str | None = None,
        name: str | None = None,
        upload_to: str | UploadToCallable = "",
        **kwargs: t.Any,
    ) -> None:
        """Initialize the ProtectedImageField with automatic path prefixing.

        Args:
            verbose_name: Human-readable name for the field.
            name: The field name.
            upload_to: Directory or callable for upload path (protected/ prefix added).
            **kwargs: Additional arguments passed to ImageField.
        """
        super().__init__(
            verbose_name=verbose_name,
            name=name,
            upload_to=_ensure_protected_prefix(upload_to),
            **kwargs,
        )


# Registry of all models using MarkdownField, without the copies that migration states build
# Format: {model_class: [field_name1, field_name2, ...]}
_markdown_field_registry: dict[type[models.Model], list[str]] = {}


def get_markdown_field_registry() -> dict[type[models.Model], list[str]]:
    """Get the registry of all models using MarkdownField.

    Returns:
        A dictionary mapping model classes to lists of field names.
    """
    return _markdown_field_registry.copy()


# Registry of JSONField lists of dicts whose items hold markdown text (e.g. Event.schedule descriptions).
# Format: {model_class: [(field_name, key), ...]}. Apps register from ``AppConfig.ready``.
_markdown_json_list_registry: dict[type[models.Model], list[tuple[str, str]]] = {}


def register_markdown_json_list(model: type[models.Model], field_name: str, key: str) -> None:
    """Declare that ``model.field_name`` is a list of dicts whose ``key`` value is sanitized markdown."""
    entries = _markdown_json_list_registry.setdefault(model, [])
    if (field_name, key) not in entries:
        entries.append((field_name, key))


def get_markdown_json_list_registry() -> dict[type[models.Model], list[tuple[str, str]]]:
    """Get the registered markdown-in-JSON-list fields as ``{model_class: [(field_name, key), ...]}``."""
    return {model: list(entries) for model, entries in _markdown_json_list_registry.items()}


if t.TYPE_CHECKING:
    _ST = t.TypeVar("_ST", contravariant=True)
    _GT = t.TypeVar("_GT", covariant=True)

    class MarkdownField(models.TextField[_ST, _GT]):
        """Type stub for MarkdownField (``null=`` decides ``str`` vs ``str | None``, like TextField)."""

        ...

else:

    class MarkdownField(models.TextField):
        """A TextField that stores sanitized markdown content.

        This field stores markdown in the database after sanitizing any embedded
        HTML to prevent XSS attacks. The frontend is responsible for rendering
        the markdown to HTML.

        Sanitization happens at save time via the field's pre_save method,
        so the stored content is always safe.

        Usage:
            class MyModel(models.Model):
                description = MarkdownField(blank=True, null=True)

            # Access markdown (already sanitized)
            obj.description  # Returns sanitized markdown string

        Supported Content:
            - Plain markdown text
            - Safe HTML tags (headers, lists, links, tables, etc.)

        Not Allowed (stripped):
            - Images (use dedicated image fields instead)
            - Iframes and embeds
            - SVG elements
            - Any JavaScript or event handlers
            - Data URIs

        Security:
            - All content is sanitized using nh3 at save time
            - Only safe HTML tags and attributes are allowed
            - URL schemes restricted to http, https, mailto
        """

        description = "A field that stores sanitized markdown content"

        def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
            """Initialize the MarkdownField."""
            super().__init__(*args, **kwargs)

        def contribute_to_class(self, cls: type[models.Model], name: str, private_only: bool = False) -> None:
            """Register this field with the model in the markdown field registry.

            This method is called by Django when the field is added to a model class.
            We use it to track all models that use MarkdownField for re-sanitization.

            Args:
                cls: The model class this field is being added to
                name: The attribute name of the field on the model
                private_only: Whether this is a private field
            """
            super().contribute_to_class(cls, name, private_only)

            # A migration state builds its own copy of every model, in its own app registry. A reference to one
            # copy keeps that whole registry in memory, so only models of the global registry are recorded.
            if cls._meta.apps is not global_apps:
                return

            if cls not in _markdown_field_registry:
                _markdown_field_registry[cls] = []
            if name not in _markdown_field_registry[cls]:
                _markdown_field_registry[cls].append(name)

        def pre_save(self, model_instance: models.Model, add: bool) -> str | None:
            """Sanitize the markdown content before saving.

            This method is called by Django just before saving the field value
            to the database. We use it to sanitize the content.

            Args:
                model_instance: The model instance being saved
                add: True if this is a new record, False if updating

            Returns:
                The sanitized value to be saved
            """
            value = getattr(model_instance, self.attname)

            if value is not None:
                sanitized = sanitize_markdown(value)
                setattr(model_instance, self.attname, sanitized)
                return sanitized

            return super().pre_save(model_instance, add)
