"""The tokens of the two links that a guest gets for their questionnaire answers (#2118).

The confirmation token is a JWT that lives as long as the waiting answers. The delete token is signed and has no
expiry. Neither one has the address or a user id.
"""

import typing as t
from uuid import UUID, uuid4

import jwt
import structlog
from django.conf import settings
from django.core import signing
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from pydantic import BaseModel, ValidationError

from accounts.jwt import create_token
from common.exception_logging import error_summary
from common.keys import (
    decode_jwt,
    signing_key,
    unsubscribe_signing_key,
    unsubscribe_verification_keys,
    verification_keys,
)
from events.models import Event, EventQuestionnaireSubmission, Organization
from events.service.guest_answers_store import GUEST_ANSWERS_LIFETIME
from events.service.tokens import get_event_token
from events.utils.frontend_urls import frontend_base_url_for
from questionnaires.models import QuestionnaireSubmission

logger = structlog.get_logger(__name__)

_DELETE_SALT = "events.guest_answers.delete"


class GuestQuestionnaireJWTPayloadSchema(BaseModel):
    """The payload of the confirmation token. ``type`` keeps it apart from every other token."""

    iss: t.Literal["https://api.letsrevel.io/"] = "https://api.letsrevel.io/"
    aud: str
    exp: int
    iat: int
    jti: str
    type: t.Literal["guest_questionnaire"] = "guest_questionnaire"
    event_id: UUID
    batch: str


def create_confirm_token(event_id: UUID, batch: str) -> str:
    """Make the token of the confirmation link.

    Args:
        event_id: The event.
        batch: The id of the request.
    """
    now = timezone.now()
    payload = GuestQuestionnaireJWTPayloadSchema(
        aud=settings.JWT_AUDIENCE,
        exp=int((now + GUEST_ANSWERS_LIFETIME).timestamp()),
        iat=int(now.timestamp()),
        jti=str(uuid4()),
        event_id=event_id,
        batch=batch,
    )
    return create_token(payload.model_dump(mode="json"), signing_key(), settings.JWT_ALGORITHM)


def decode_confirm_token(token: str) -> tuple[GuestQuestionnaireJWTPayloadSchema, bool]:
    """Read a confirmation token.

    Args:
        token: The token from the link.

    Returns:
        The payload, and True when the token is past its lifetime.

    Raises:
        HttpError: 400 if the signature or the type of the token is wrong.
    """
    try:
        # ``exp`` is compared here, so that an ended token still names its event.
        raw = decode_jwt(
            token,
            verification_keys(),
            algorithms=[settings.JWT_ALGORITHM],
            audience=settings.JWT_AUDIENCE,
            options={"verify_exp": False},
        )
    except jwt.PyJWTError:
        logger.warning("guest_questionnaire_token_invalid")
        raise HttpError(400, str(_("Invalid token.")))
    try:
        payload = GuestQuestionnaireJWTPayloadSchema.model_validate(raw)
    except ValidationError as e:
        logger.warning("guest_questionnaire_payload_invalid", error=error_summary(e))
        raise HttpError(400, str(_("Invalid token payload.")))
    return payload, payload.exp <= timezone.now().timestamp()


def create_delete_token(batch: str, event_id: UUID) -> str:
    """Make the token of the delete link. It has no expiry, so it uses the keys that outlive a key rotation.

    Args:
        batch: The id of the request.
        event_id: The event.
    """
    return signing.dumps([batch, str(event_id)], key=unsubscribe_signing_key(), salt=_DELETE_SALT)


def decode_delete_token(token: str) -> tuple[str, UUID] | None:
    """The request id and the event id of a delete token, or None when the token is not valid."""
    key, *fallbacks = unsubscribe_verification_keys()
    try:
        batch, event_id = signing.loads(token, key=key, salt=_DELETE_SALT, fallback_keys=[*fallbacks])
        return str(batch), UUID(event_id)
    except signing.BadSignature, TypeError, ValueError:
        return None


def confirm_url(organization: Organization, token: str) -> str:
    """The page where a guest sends the answers."""
    return f"{frontend_base_url_for(organization)}/events/confirm-questionnaire?token={token}"


def delete_url(organization: Organization, token: str) -> str:
    """The page where a guest deletes the answers."""
    return f"{frontend_base_url_for(organization)}/events/delete-answers?token={token}"


def invitation_link_for_submission(submission_id: UUID) -> str | None:
    """The token of the invitation link that opens the event of a guest's submission.

    Args:
        submission_id: The submission.

    Returns:
        The token, or None when everybody can see the event, or when the guest had no link or it has ended.
    """
    row = (
        EventQuestionnaireSubmission.objects.filter(submission_id=submission_id, guest_link__isnull=False)
        .exclude(event__visibility__in=Event.Visibility.publicly_accessible())
        .only("guest_link_id", "event_id")
        .first()
    )
    link = get_event_token(row.guest_link_id) if row is not None and row.guest_link_id else None
    return link.pk if link is not None and row is not None and link.event_id == row.event_id else None


def delete_url_for_submission(submission_id: UUID | str) -> str | None:
    """The delete link for a submission that a guest sent, or None for every other submission.

    Args:
        submission_id: The submission.
    """
    submission = QuestionnaireSubmission.objects.filter(pk=submission_id).only("metadata", "questionnaire_id").first()
    if submission is None:
        return None
    batch = (submission.metadata or {}).get("guest_batch")
    source_event = submission.source_event
    if not batch or source_event is None:
        return None
    # Not through the event: the link also works after the event is deleted.
    organization = Organization.objects.filter(org_questionnaires__questionnaire=submission.questionnaire_id).first()
    if organization is None:
        return None
    return delete_url(organization, create_delete_token(batch, UUID(source_event["event_id"])))
