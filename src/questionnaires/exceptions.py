"""Custom exceptions for the questionnaires app."""

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

# The texts that a client gets for the two exceptions of the same name.
CROSS_QUESTIONNAIRE_MESSAGE = _("You submitted answers refer to a different questionnaire.")
MISSING_MANDATORY_MESSAGE = _("You are missing mandatory answers.")


class QuestionnaireException(Exception):
    """Base exception for the questionnaires app."""


class CrossQuestionnaireSectionError(ValidationError):
    """Raised when a section is assigned to a question of a different questionnaire."""


class DisallowedMultipleAnswersError(ValidationError):
    """Raised when multiple answers are submitted for a single-answer question."""


class CrossQuestionnaireSubmissionError(QuestionnaireException):
    """Raised when a submission contains answers for a different questionnaire."""


class MissingMandatoryAnswerError(QuestionnaireException):
    """Raised when a mandatory answer is missing from a submission."""


class SectionIntegrityError(QuestionnaireException):
    """Raised when a section's integrity is compromised."""


class QuestionIntegrityError(QuestionnaireException):
    """Raised when a question's integrity is compromised."""


class SubmissionDeletedError(QuestionnaireException):
    """Raised when a submission or its answers are deleted before its evaluation is written."""


class SubmissionInDraftError(QuestionnaireException):
    """Raised when a submission is in draft mode and an evaluation is triggered."""


class CrossQuestionnaireOptionDependencyError(ValidationError):
    """Raised when depends_on_option references an option from a different questionnaire."""


class FileValidationError(QuestionnaireException):
    """Base class for file upload validation errors."""


class FileOwnershipError(FileValidationError):
    """Raised when a user tries to use files they don't own."""


class FileLimitExceededError(FileValidationError):
    """Raised when file count exceeds question's max_files limit."""


class InvalidFileMimeTypeError(FileValidationError):
    """Raised when file MIME type doesn't match allowed types."""


class FileSizeExceededError(FileValidationError):
    """Raised when file size exceeds question's max_file_size limit."""


class DisallowedMimeTypeError(FileValidationError):
    """Raised when uploading a file with a MIME type not in the global allowlist."""
