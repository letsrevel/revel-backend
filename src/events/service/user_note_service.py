"""Private organizer notes about users (see ``OrganizationUserNote``)."""

import html
import typing as t
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.sanitizers import sanitize_markdown
from common.utils import get_or_create_with_race_protection
from events.models import (
    MembershipRecord,
    Organization,
    OrganizationUserNote,
)
from events.models.user_note import USER_NOTE_MAX_LENGTH
from events.service.holder_visibility import is_known_holder


def get_note(organization: Organization, user_id: UUID) -> OrganizationUserNote:
    """Return the organization's note about ``user_id`` or raise 404."""
    return get_object_or_404(
        OrganizationUserNote.objects.select_related("updated_by"), organization=organization, user_id=user_id
    )


def get_note_body(organization_id: UUID, user_id: UUID) -> str | None:
    """Return just the note body (one query), or ``None`` when there is no note."""
    return (
        OrganizationUserNote.objects.filter(organization_id=organization_id, user_id=user_id)
        .values_list("body", flat=True)
        .first()
    )


def _check_length(body: str) -> None:
    if len(html.unescape(body)) > USER_NOTE_MAX_LENGTH:
        raise HttpError(400, str(_("The note is too long.")))


def _check_not_empty(body: str) -> None:
    if not sanitize_markdown(body).strip():
        raise HttpError(400, str(_("The note is empty.")))


def upsert_note(organization: Organization, user_id: UUID, body: str, updated_by: RevelUser) -> OrganizationUserNote:
    """Create or replace the note about ``user_id`` and record who wrote it.

    Bodies are stored and returned as typed (``&`` and ``<`` are not HTML-escaped). A body returned
    by the API and saved back unchanged stays valid: the 5000-character cap applies to the unescaped
    text, and ``MarkdownField`` sanitizes on save and is idempotent, so the round trip is stable
    (same as event descriptions).

    Raises:
        Http404: The user does not exist or has no relationship with the organization (same
            answer for both, so the endpoint is no existence oracle).
        HttpError: 400 when the body is empty after stripping/sanitizing or exceeds the cap.
    """
    body = body.strip()
    _check_length(body)
    user = get_object_or_404(RevelUser, pk=user_id)
    if not is_known_holder(organization, user):
        raise Http404
    _check_not_empty(body)
    note, created = get_or_create_with_race_protection(
        OrganizationUserNote,
        Q(organization=organization, user=user),
        {"organization": organization, "user": user, "body": body, "updated_by": updated_by},
    )
    if not created:
        note.body = body
        note.updated_by = updated_by
        note.save(update_fields=["body", "updated_by", "updated_at"])
    return note


def delete_note(organization: Organization, user_id: UUID) -> None:
    """Delete the note about ``user_id`` (404 if none)."""
    get_note(organization, user_id).delete()


def get_record_note(organization: Organization, record_id: UUID) -> OrganizationUserNote:
    """Return the note of a register entry (404 if none): the user's note once linked to a known holder, else its own.

    A record linked to an account that is not a known holder keeps its note on the record (a merge does not
    move a note onto such an account), so staff still see it. Once the holder becomes known, their user note
    wins if it exists; otherwise the record's own note is still shown.
    """
    record = get_object_or_404(MembershipRecord, pk=record_id, organization=organization)
    if record.user_id is not None and is_known_holder(organization, record.user):  # type: ignore[arg-type]  # user_id checked
        user_note = OrganizationUserNote.objects.select_related("updated_by").filter(
            organization=organization, user_id=record.user_id
        )
        if (note := user_note.first()) is not None:
            return note
    return get_object_or_404(
        OrganizationUserNote.objects.select_related("updated_by"), organization=organization, record=record
    )


def _upsert(
    organization: Organization, target: Q, create: dict[str, t.Any], body: str, updated_by: RevelUser
) -> OrganizationUserNote:
    note, created = get_or_create_with_race_protection(
        OrganizationUserNote,
        target,
        {"organization": organization, "body": body, "updated_by": updated_by, **create},
    )
    if not created:
        note.body = body
        note.updated_by = updated_by
        note.save(update_fields=["body", "updated_by", "updated_at"])
    return note


def _lock_record(organization: Organization, record_id: UUID) -> MembershipRecord:
    record = (
        MembershipRecord.objects.select_for_update(of=("self",)).filter(pk=record_id, organization=organization).first()
    )
    if record is None:
        raise Http404
    return record


def upsert_record_note(
    organization: Organization, record_id: UUID, body: str, updated_by: RevelUser
) -> OrganizationUserNote:
    """Create or replace the note of a register entry and record who wrote it.

    A linked entry proxies to its user's note, under the same rule as ``upsert_note``: the user must be
    known to the organization through their own acts (a box-office day membership is not). An unlinked
    entry, or one linked to a user who is not a known holder, keeps its own note. A record note that predates
    the holder becoming known is converted into the account's note on the first edit.

    Raises:
        Http404: The entry does not exist in the organization.
        HttpError: 400 when the body is empty or too long, or the entry was merged into another one.
    """
    body = body.strip()
    _check_length(body)
    _check_not_empty(body)
    with transaction.atomic():
        record = _lock_record(organization, record_id)
        if record.merged_into_id is not None:
            raise HttpError(
                400,
                str(
                    _("A merged register entry has no note of its own; edit the note on the entry it was merged into.")
                ),
            )
        # A record linked to a non-holder keeps writing to its own note (mirrors ``get_record_note``): the note
        # never lands on an account that has no standing with the organization.
        if record.user_id is not None and is_known_holder(organization, record.user):  # type: ignore[arg-type]  # user_id checked
            user_note = OrganizationUserNote.objects.filter(organization=organization, user_id=record.user_id).first()
            record_note = OrganizationUserNote.objects.filter(organization=organization, record=record).first()
            if user_note is None and record_note is not None:
                # The holder became known after the note was written on the record: move it onto the account
                # in place, so exactly one note remains and a later delete reveals nothing older.
                record_note.user_id, record_note.record = record.user_id, None
                record_note.body, record_note.updated_by = body, updated_by
                record_note.save(update_fields=["user", "record", "body", "updated_by", "updated_at"])
                return record_note
            return _upsert(
                organization,
                Q(organization=organization, user_id=record.user_id),
                {"user_id": record.user_id},
                body,
                updated_by,
            )
        return _upsert(organization, Q(organization=organization, record=record), {"record": record}, body, updated_by)


def delete_record_note(organization: Organization, record_id: UUID) -> None:
    """Delete the note of a register entry (the user's note when linked); 404 if none.

    For a known holder the record's own note goes too, so deleting never reveals an older hidden note.
    """
    with transaction.atomic():
        record = _lock_record(organization, record_id)
        note = get_record_note(organization, record_id)
        if note.user_id is not None:
            OrganizationUserNote.objects.filter(organization=organization, record=record).delete()
        note.delete()
