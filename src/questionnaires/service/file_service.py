"""Service layer for questionnaire file management."""

import hashlib

import magic
import structlog
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils.translation import gettext_lazy as _
from ninja.files import UploadedFile

from accounts.models import RevelUser
from common.service.upload_service import create_file_audit_and_scan
from common.utils import strip_exif

from ..exceptions import DisallowedMimeTypeError, FileSizeExceededError, InvalidFileMimeTypeError
from ..models import QuestionnaireFile
from ..schema import ALLOWED_QUESTIONNAIRE_MIME_TYPES, IMAGE_MIME_TYPES

logger = structlog.get_logger(__name__)

# Global maximum file size for questionnaire uploads (10MB)
# This is a hard limit before any processing - individual questions may have lower limits.
MAX_UPLOAD_FILE_SIZE = 10 * 1024 * 1024  # 10MB


def upload_questionnaire_file(user: RevelUser, file: UploadedFile) -> QuestionnaireFile:
    """Upload a file to user's questionnaire file library.

    Handles:
    - Global file size validation (before processing)
    - MIME type detection from file content (not trusting client headers)
    - MIME type validation against global allowlist
    - EXIF stripping for image uploads (privacy protection)
    - SHA-256 hash calculation for deduplication (after EXIF strip)
    - Race condition handling via IntegrityError
    - File storage with UUID path
    - Audit logging
    - Malware scan scheduling

    Args:
        user: The user uploading the file.
        file: The uploaded file.

    Returns:
        QuestionnaireFile: The created or existing file record.

    Raises:
        FileSizeExceededError: If the file exceeds the global maximum size.
        DisallowedMimeTypeError: If the detected MIME type is not in the global allowlist.
        InvalidFileMimeTypeError: If an image cannot be decoded or is too large.
    """
    # Validate global file size limit before processing
    if file.size and file.size > MAX_UPLOAD_FILE_SIZE:
        raise FileSizeExceededError(
            str(_("File exceeds maximum upload size of {}MB.").format(MAX_UPLOAD_FILE_SIZE // (1024 * 1024)))
        )

    # Read file content for MIME detection
    file_content = file.read()
    file.seek(0)

    # Detect actual MIME type from file content (not trusting client header)
    detected_mime_type = magic.from_buffer(file_content, mime=True)

    # Validate MIME type against global allowlist
    if detected_mime_type not in ALLOWED_QUESTIONNAIRE_MIME_TYPES:
        raise DisallowedMimeTypeError(
            str(
                _(
                    "File type '{}' is not allowed. Allowed types: documents, images, audio, video, and archives."
                ).format(detected_mime_type)
            )
        )

    # Strip EXIF metadata from images for privacy protection
    # This removes GPS coordinates, camera info, timestamps, etc.
    if detected_mime_type in IMAGE_MIME_TYPES:
        try:
            file = strip_exif(file)  # type: ignore[assignment]
        except OSError, ValueError, ValidationError:
            # OSError covers PIL.UnidentifiedImageError (content libmagic accepts but Pillow
            # cannot decode); ValueError is Pillow's error for some malformed data; ValidationError is
            # the oversized-image guard.
            raise InvalidFileMimeTypeError(str(_("File is not a valid image.")))
        # Re-read the processed content for hashing
        file_content = file.read()
        file.seek(0)

    # Calculate hash on the processed content (after EXIF strip for images)
    file_hash = hashlib.sha256(file_content).hexdigest()

    # Check for existing file with same hash (deduplication)
    existing = QuestionnaireFile.objects.filter(uploader=user, file_hash=file_hash).first()
    if existing:
        return existing

    # Use the detected MIME type (more secure than client-provided)
    mime_type = detected_mime_type
    original_filename = file.name or "unnamed"

    # Create the file record with atomic transaction for race condition safety
    try:
        questionnaire_file = _create_file_record(
            user=user,
            file=file,
            original_filename=original_filename,
            file_hash=file_hash,
            mime_type=mime_type,
            file_size=len(file_content),
        )
    except IntegrityError:
        # Race condition - file was created by another request
        existing = QuestionnaireFile.objects.filter(uploader=user, file_hash=file_hash).first()
        if existing:
            return existing
        raise

    # Create audit record and trigger malware scan using shared helper
    create_file_audit_and_scan(
        app="questionnaires",
        model="questionnairefile",
        instance_pk=questionnaire_file.pk,
        field="file",
        file_hash=file_hash,
        uploader_email=user.email,
        file_path=questionnaire_file.file.name or "",
    )

    # Trigger thumbnail generation for image files
    if detected_mime_type in IMAGE_MIME_TYPES:
        from common.thumbnails.tasks import generate_thumbnails_task

        transaction.on_commit(
            lambda: generate_thumbnails_task.delay(
                app="questionnaires",
                model="questionnairefile",
                pk=str(questionnaire_file.pk),
                field="file",
            ),
            robust=True,  # a broker failure must not fail the stored upload (#1446)
        )

    return questionnaire_file


@transaction.atomic
def _create_file_record(
    *,
    user: RevelUser,
    file: UploadedFile,
    original_filename: str,
    file_hash: str,
    mime_type: str,
    file_size: int,
) -> QuestionnaireFile:
    """Create a QuestionnaireFile record atomically. When the row cannot be saved, its stored file is deleted."""
    questionnaire_file = QuestionnaireFile(
        uploader=user,
        original_filename=original_filename,
        file_hash=file_hash,
        mime_type=mime_type,
        file_size=file_size,
    )
    questionnaire_file.file.save(original_filename, file, save=False)
    try:
        questionnaire_file.save()
    except Exception:
        try:
            questionnaire_file.file.delete(save=False)
        except Exception:  # the caller needs the save error, not this one
            logger.error("questionnaire_file_cleanup_failed", user_id=str(user.pk), exc_info=True)
        raise
    return questionnaire_file
