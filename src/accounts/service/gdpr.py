"""Privacy utils (GDPR Art. 15 data export, Art. 17 erasure of history mirrors).

Export policy is an explicit **allowlist**: every relation pointing at
``RevelUser`` — including the hidden (``related_name='+'``) ones — must have an
entry in :data:`EXPORT_RULES`, either included (optionally with a custom
serializer / field excludes) or excluded with a documented reason. Unmapped
relations are skipped at runtime (default-deny) and rejected by the registry
guard test, so a new model with a user FK forces an explicit export decision
instead of silently joining the export (#798).

Two leak classes drove this design:

* **Actor relations** — rows where the user is the acting staff member/admin
  (``decided_by``, ``checked_in_by``, ``recorded_by``, evaluator, …) are about
  *other* data subjects and must never appear in this user's export.
* **Business internals** — M2M expansion of organizations dumped VAT/billing/
  fee data to mere members; those are now reduced to id/name/slug.

Erasure has its own blind spot: ``django-simple-history`` mirrors carry
``db_constraint=False, on_delete=DO_NOTHING`` FKs, so ``user.delete()`` cannot
reach them — see :func:`purge_user_history`.
"""

import dataclasses
import datetime
import enum
import io
import json
import typing as t
import unicodedata
import zipfile
from uuid import UUID, uuid4

import structlog
from django.contrib.gis.geos import Point
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.db import transaction
from django.db.models import CASCADE, ForeignKey, ManyToManyRel, ManyToOneRel, Model, OneToOneRel, Q
from django.db.models.fields.files import FieldFile
from django.forms.models import model_to_dict
from django.utils import timezone
from simple_history.models import registered_models
from simple_history.utils import get_history_manager_for_model

from accounts.models import ReferralPayout, ReferralPayoutStatement, RevelUser, UserDataExport
from common.exception_logging import error_summary, traceback_without_text
from common.signing import generate_signed_url, is_protected_path
from questionnaires.models import (
    FreeTextAnswer,
    MultipleChoiceAnswer,
    QuestionnaireSubmission,
)

logger = structlog.get_logger(__name__)

# Signed URLs inside the export share the lifetime of the export download link
# (7 days). Single source of truth: accounts/tasks/gdpr.py aliases this as
# DATA_EXPORT_URL_EXPIRES_IN, so the two can never drift.
EXPORT_FILE_URL_EXPIRES_IN = 7 * 24 * 60 * 60

_EXPORT_FALLBACK = "[This field could not be exported]"


def _sanitize_dict_keys(data: t.Any) -> t.Any:
    """Recursively convert all dict keys to strings before JSON serialization.

    The stdlib ``json`` module coerces int, float, bool and None keys itself but
    rejects other key types (e.g. UUID). Django's model_to_dict can return
    non-string keys (e.g., FK ids), so we stringify them all up front.

    Args:
        data: Data structure to sanitize

    Returns:
        Data with all dict keys as strings
    """
    if isinstance(data, dict):
        return {str(k): _sanitize_dict_keys(v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [_sanitize_dict_keys(item) for item in data]
    return data


def _file_url(field_file: FieldFile) -> str | None:
    """URL for a file field — signed (7 days) for protected paths.

    Raw ``.url`` on a protected path is a dead link (the file server requires
    a signature), so exports sign it for the same lifetime as the export
    download link.
    """
    if not field_file:
        return None
    name = getattr(field_file, "name", None)
    if isinstance(name, str) and is_protected_path(name):
        return generate_signed_url(name, expires_in=EXPORT_FILE_URL_EXPIRES_IN)
    return field_file.url


def _default_serializer(obj: t.Any) -> t.Any:
    """Handle types the stdlib ``json`` module cannot serialize on its own.

    The stdlib handles str, int, float, bool, None, dict, list and tuple. This
    function covers the rest: datetime/date/time (ISO 8601 via ``isoformat()``,
    which is what the export used when orjson did this natively), UUID, enums,
    dataclasses and the Django-specific types (file fields, PostGIS points).
    Anything else falls back to ``str()``.

    Args:
        obj: Object to serialize

    Returns:
        JSON-serializable representation
    """
    # datetime is a subclass of date; isoformat() gives RFC 3339 style output
    # ("+00:00" offset for aware values, no offset for naive, no ".000000").
    if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
        return obj.isoformat()

    if isinstance(obj, UUID):
        return str(obj)

    if isinstance(obj, enum.Enum):
        return obj.value

    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)

    # Handle FileField/ImageField - convert to (signed) URL
    if isinstance(obj, FieldFile):
        try:
            url = _file_url(obj)
            if url is not None:
                return url
        except Exception:
            # File doesn't exist or storage issue
            logger.debug("gdpr_export_file_url_failed", field_name=getattr(obj, "name", None))
        return _EXPORT_FALLBACK

    # Handle PostGIS Point - convert to GeoJSON
    if isinstance(obj, Point):
        return {
            "type": "Point",
            "coordinates": [obj.x, obj.y],
        }

    # Fallback: try string representation
    try:
        return str(obj)
    except Exception:
        # If even str() fails, use generic fallback
        # We could raise TypeError here, but we want to be permissive for GDPR exports
        logger.warning(
            "gdpr_export_field_serialization_fallback",
            object_type=type(obj).__name__,
        )
        return _EXPORT_FALLBACK


def _dump(obj: Model, exclude: tuple[str, ...] = ()) -> dict[str, t.Any]:
    """Dump a model row for export: ``model_to_dict`` minus excludes, plus pk/timestamps.

    ``model_to_dict`` drops ``editable=False`` fields, which strips the pk and
    ``created_at``/``updated_at`` from every row — an Art. 12(1)
    intelligibility problem. So this re-adds ``id`` (the pk) unconditionally,
    and ``created_at``/``updated_at`` when the model defines them.

    Args:
        obj: The model instance to dump.
        exclude: Field names to drop from the ``model_to_dict`` output.

    Returns:
        The row as a plain dict, ready for JSON serialization.
    """
    data = {k: v for k, v in model_to_dict(obj).items() if k not in exclude}
    data["id"] = obj.pk
    for ts_field in ("created_at", "updated_at"):
        if hasattr(obj, ts_field):
            data[ts_field] = getattr(obj, ts_field)
    return data


# ---------------------------------------------------------------------------
# Custom per-relation serializers (value only; the registry supplies the key)
# ---------------------------------------------------------------------------


def _serialize_org_summaries(user: RevelUser, accessor: str) -> list[dict[str, t.Any]]:
    """Organizations the user belongs to, reduced to identity fields.

    Full ``Organization`` rows carry VAT/billing/fee/Stripe data that belongs
    to the business, not to the member — the membership itself is exported via
    the user's own ``OrganizationMember``/``OrganizationStaff`` rows.
    """
    return [{"id": org.pk, "name": org.name, "slug": org.slug} for org in getattr(user, accessor).all()]


def _serialize_owned_organizations(user: RevelUser) -> list[dict[str, t.Any]]:
    """Organizations the user owns, minus the member/staff rosters.

    The owner's org business data is their own (sole-trader case), but the
    members/staff M2M pk lists are other people's identifiers.
    """
    return [_dump(org, exclude=("members", "staff_members")) for org in user.owned_organizations.all()]


def _normalized_name(name: str) -> str:
    return unicodedata.normalize("NFC", " ".join(name.split()).casefold())


def _is_other_name(name: str, user: RevelUser) -> bool:
    """Whether a typed name is filled in and is not one of the user's own names or addresses.

    The match is exact (apart from case, spacing and Unicode form): when in doubt, the name is another person's.
    """
    if not name:
        return False
    own = (user.preferred_name, user.get_full_name(), user.get_display_name(), user.username, user.email)
    # Cut to the column width: a register row stores at most 255 characters of an own name.
    return _normalized_name(name) not in {_normalized_name(value[:255]) for value in own}


def _serialize_tickets(user: RevelUser) -> list[dict[str, t.Any]]:
    """Tickets the user holds; ``guest_name`` stays only when it is one of the user's own names.

    A buyer types a name for each ticket, so it can be the name of another person. For a ticket that another
    person will use (#2072), only ``day_member_state`` is added: the rest of that row is the person's data.
    """
    from events.service import day_member_view

    rows = []
    for ticket in user.tickets.select_related("day_member"):
        row = _dump(ticket)
        if day_member := day_member_view.for_buyer(ticket):  # not the stored state, which would show a ban
            row["day_member_state"] = day_member.state.value
        if _is_other_name(ticket.guest_name, user):
            del row["guest_name"]
        rows.append(row)
    return rows


def _serialize_membership_records(user: RevelUser) -> list[dict[str, t.Any]]:
    """The organization-kept register rows about the user, without the staff actor or internal ids.

    A row from a ticket can hold the ticket's guest name, so ``full_name`` stays on it only when it is one of the
    user's current names (a former name or a staff correction is left out too). On every other row, ``full_name``
    is the account's own name or text that staff wrote about the user, and it stays.
    """
    rows = []
    for record in user.membership_records.all():
        row = _dump(record, exclude=("created_by", "invite_token", "duplicate_claimant"))
        if record.source == record.Source.TICKET and _is_other_name(record.full_name, user):
            del row["full_name"]
        rows.append(row)
    return rows


def _without_descriptions(line_items: list[dict[str, t.Any]]) -> list[dict[str, t.Any]]:
    """Invoice lines without their description, which can carry the guest name of a ticket."""
    return [{k: v for k, v in line.items() if k != "description"} for line in line_items]


def _serialize_attendee_invoices(user: RevelUser) -> list[dict[str, t.Any]]:
    """The buyer's invoices; one that was never issued has no line descriptions and no PDF link.

    A status that is not named here counts as not issued.
    """
    rows = []
    for invoice in user.attendee_invoices.all():
        row = _dump(invoice)
        issued = invoice.status in (invoice.InvoiceStatus.ISSUED, invoice.InvoiceStatus.CANCELLED)
        if not issued or invoice.issued_at is None:
            row["line_items"] = _without_descriptions(invoice.line_items)
            del row["pdf_file"]
        rows.append(row)
    return rows


def _serialize_skipped_fiscal_documents(user: RevelUser) -> list[dict[str, t.Any]]:
    """The buyer's skipped invoices and credit notes, without the line descriptions.

    A description can carry the guest name of the ticket, which can be another person's, so it is always left out.
    """
    rows = []
    for document in user.skipped_fiscal_documents.all():
        row = _dump(document, exclude=("resolved_by", "payments", "refunds"))
        row["line_items"] = _without_descriptions(document.line_items)
        rows.append(row)
    return rows


def _serialize_claimed_potluck_items(user: RevelUser) -> list[dict[str, t.Any]]:
    """Potluck items the user claimed; the note stays only when the user created the item."""
    rows = []
    for item in user.potluck_items.all():
        row = _dump(item, exclude=("created_by",))
        if item.created_by_id != user.id:
            del row["note"]
        rows.append(row)
    return rows


def _serialize_waitlisted_events(user: RevelUser) -> list[dict[str, t.Any]]:
    """Events the user is waitlisted for, reduced to identity fields."""
    return [
        {"id": event.pk, "name": event.name, "slug": event.slug, "start": event.start} for event in user.waitlist.all()
    ]


def _serialize_referral(user: RevelUser) -> dict[str, t.Any] | None:
    """The referral that brought this user in (code string, not user ids)."""
    referral = getattr(user, "referral", None)
    if referral is None:
        return None
    return {
        "referral_code": referral.referral_code.code,
        "revenue_share_percent": referral.revenue_share_percent,
        "created_at": referral.created_at,
    }


def _serialize_notification_preferences(user: RevelUser) -> dict[str, t.Any] | None:
    """Notification preferences, with muted organizations reduced to identity fields (#1031)."""
    prefs = getattr(user, "notification_preferences", None)
    if prefs is None:
        return None
    data = _dump(prefs, exclude=("muted_organizations",))
    data["muted_organizations"] = [
        {"id": org.pk, "name": org.name, "slug": org.slug} for org in prefs.muted_organizations.all()
    ]
    return data


def _serialize_email_suppression(user: RevelUser) -> dict[str, t.Any] | None:
    """Current suppression status of the user's address: reason and since, no provider detail (#1038)."""
    from notifications.service.email_policy import suppression_for

    row = suppression_for(user.email) if user.email else None
    return {"reason": row.reason, "since": row.updated_at} if row else None


def _serialize_referrals_made(user: RevelUser) -> list[dict[str, t.Any]]:
    """Referrals generated by the user's code — without the referred users' ids."""
    return [
        {"revenue_share_percent": referral.revenue_share_percent, "created_at": referral.created_at}
        for referral in user.referrals_made.all()
    ]


def _serialize_referral_payouts(user: RevelUser) -> list[dict[str, t.Any]]:
    """Payouts earned on the user's referrals, without the referral's user ids."""
    return [
        {
            "period_start": payout.period_start,
            "period_end": payout.period_end,
            "net_platform_fees": payout.net_platform_fees,
            "payout_amount": payout.payout_amount,
            "rolled_over_amount": payout.rolled_over_amount,
            "currency": payout.currency,
            "status": payout.status,
            "stripe_transfer_id": payout.stripe_transfer_id,
            "created_at": payout.created_at,
        }
        for payout in ReferralPayout.objects.filter(referral__referrer=user)
    ]


def _serialize_referral_payout_statements(user: RevelUser) -> list[dict[str, t.Any]]:
    """Per-payout statement lines for the user's referral payouts (depth 2)."""
    statements = ReferralPayoutStatement.objects.filter(payout__referral__referrer=user)
    return [_dump(statement, exclude=("payout",)) for statement in statements]


def _serialize_attendee_invoice_credit_notes(user: RevelUser) -> list[dict[str, t.Any]]:
    """Credit notes issued against the user's own invoices (depth 2)."""
    from events.models import AttendeeInvoiceCreditNote

    return [_dump(note) for note in AttendeeInvoiceCreditNote.objects.filter(invoice__user=user)]


def _serialize_membership_payments(user: RevelUser) -> list[dict[str, t.Any]]:
    """Payments recorded against the user's own membership subscriptions (depth 2).

    ``recorded_by`` is the staff member who booked the payment — third-party
    data — so it is stripped; ``subscription`` is kept because it links back to
    the user's exported ``membership_subscriptions`` rows.
    """
    from events.models import MembershipPayment

    return [
        _dump(payment, exclude=("recorded_by",))
        for payment in MembershipPayment.objects.filter(subscription__user=user)
    ]


def _serialize_organization_invitations(user: RevelUser) -> list[dict[str, t.Any]]:
    """Personal membership invitations the user received, without the claim secret or the inviting staff member.

    Args:
        user: The invitee

    Returns:
        One entry per invitation: organization, tier, dates and whether it was accepted
    """
    invitations = user.organization_invitations.select_related("organization", "membership_tier").all()
    return [
        {
            "organization_name": invitation.organization.name,
            "tier_name": invitation.membership_tier.name if invitation.membership_tier else None,
            "invited_at": invitation.created_at,
            "expires_at": invitation.expires_at,
            "accepted": invitation.uses >= invitation.max_uses,
        }
        for invitation in invitations
    ]


def _serialize_dietary_restrictions(user: RevelUser) -> list[dict[str, t.Any]]:
    """Serialize dietary restrictions with expanded food_item details.

    Args:
        user: The user whose restrictions to serialize

    Returns:
        List of restrictions with food_item name included
    """
    restrictions = user.dietary_restrictions.select_related("food_item").all()
    return [
        {
            "food_item_name": restriction.food_item.name,
            "restriction_type": restriction.restriction_type,
            "notes": restriction.notes,
            "is_public": restriction.is_public,
            "created_at": restriction.created_at,
        }
        for restriction in restrictions
    ]


def _serialize_dietary_preferences(user: RevelUser) -> list[dict[str, t.Any]]:
    """Serialize dietary preferences with expanded preference details.

    Args:
        user: The user whose preferences to serialize

    Returns:
        List of preferences with preference name included
    """
    preferences = user.dietary_preferences.select_related("preference").all()
    return [
        {
            "preference_name": pref.preference.name,
            "comment": pref.comment,
            "is_public": pref.is_public,
            "created_at": pref.created_at,
        }
        for pref in preferences
    ]


def _serialize_questionnaire_data(user_id: UUID) -> dict[str, list[dict[str, t.Any]]]:
    """Special case serializer for detailed questionnaire data."""
    submissions = QuestionnaireSubmission.objects.filter(user_id=user_id).select_related("questionnaire", "evaluation")
    data = []
    for sub in submissions:
        sub_data: dict[str, t.Any] = {
            "submission_id": sub.id,
            "questionnaire_name": sub.questionnaire.name,
            "status": sub.status,
            "submitted_at": sub.submitted_at,
            "evaluation": None,
            "answers": [],
        }
        if hasattr(sub, "evaluation") and sub.evaluation:
            sub_data["evaluation"] = {
                "status": sub.evaluation.status,
                "score": sub.evaluation.score,
                "comments": sub.evaluation.comments,
            }

        answers: list[dict[str, t.Any]] = []
        mc_answers = MultipleChoiceAnswer.objects.filter(submission=sub).select_related("question", "option")
        for mc_ans in mc_answers:
            answers.append(
                {
                    "type": "multiple_choice",
                    "question": mc_ans.question.question,
                    "answer": mc_ans.option.option,
                }
            )

        ft_answers = FreeTextAnswer.objects.filter(submission=sub).select_related("question")
        for ft_ans in ft_answers:
            answers.append(
                {
                    "type": "free_text",
                    "question": ft_ans.question.question,
                    "answer": ft_ans.answer,
                }
            )

        sub_data["answers"] = answers
        data.append(sub_data)
    return {"questionnaire_submissions": data}


# ---------------------------------------------------------------------------
# Export registry
# ---------------------------------------------------------------------------

_Serializer = t.Callable[[RevelUser], t.Any]


@dataclasses.dataclass(frozen=True)
class ExportRule:
    """Export decision for one reverse relation on ``RevelUser``.

    * ``include=False`` — never exported; ``reason`` documents why.
    * ``include=True, serializer=None`` — generic ``_dump`` (minus
      ``exclude_fields``); single object for one-to-one relations, list
      otherwise.
    * ``include=True, serializer=...`` — callable receives the user and
      returns the exported value.
    """

    include: bool
    reason: str = ""
    serializer: _Serializer | None = None
    exclude_fields: tuple[str, ...] = ()


_EXCLUDED_THIRD_PARTY = "third-party data handled in a staff/admin capacity"
_EXCLUDED_ORGANIZER_NOTE = (
    "organizer-authored record; the organization is the controller and answers access requests to it"
)
_EXCLUDED_MODERATION = "moderation/fraud-prevention record — excluded pending policy decision (#798)"
# simple-history mirrors duplicate rows that are already exported in their live
# form; re-exporting them would repeat the same personal data once per edit.
# Erasure still has to reach them — see purge_user_history().
_EXCLUDED_HISTORY_MIRROR = "simple-history mirror of a live row that is exported in its current form"
_EXCLUDED_HISTORY_ACTOR = "simple-history actor column — audit of edits made to other subjects' rows"
# OAuth credential material: access/refresh/ID tokens and authorization grants are bearer
# secrets, and a downloadable zip is the wrong place for anything that can be replayed. The
# user-facing record of *which* apps hold access to their account is the Connected Apps screen
# (``GET /api/oauth/connections``), which lists app identity and granted scopes and lets the user
# revoke — so excluding the rows removes no transparency the user cannot get elsewhere.
_EXCLUDED_OAUTH_CREDENTIAL = (
    "OAuth credential material (bearer token / authorization grant) — see Connected Apps "
    "for the record of which applications hold access"
)

EXPORT_RULES: dict[str, ExportRule] = {
    # --- accounts ---
    "dietary_restrictions": ExportRule(include=True, serializer=_serialize_dietary_restrictions),
    "dietary_preferences": ExportRule(include=True, serializer=_serialize_dietary_preferences),
    "verification_reminder_tracking": ExportRule(include=True),
    # The user's objection to organizations receiving their name in webhook messages (#1683).
    "attendee_name_objection": ExportRule(include=True),
    "global_bans": ExportRule(include=False, reason=_EXCLUDED_MODERATION),
    # Transparency: *that* the user was impersonated and when — not the admin's
    # identity/IP/user-agent (third-party staff data) nor the token id.
    "impersonations_received": ExportRule(
        include=True, exclude_fields=("admin_user", "token_jti", "ip_address", "user_agent")
    ),
    "impersonations_performed": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "referral": ExportRule(include=True, serializer=_serialize_referral),
    "referrals_made": ExportRule(include=True, serializer=_serialize_referrals_made),
    "referral_code": ExportRule(include=True),
    # The user's own referral-program applications/invites; ``decided_by`` is the deciding
    # staff member (third party), ``user`` is the subject themselves.
    "referral_applications": ExportRule(include=True, exclude_fields=("decided_by", "user")),
    # Ownership transfers (#1668): the user's own side only; the administrator, the ender and the audit
    # reason are staff data.
    # Each side also leaves out the other party's account and address.
    "ownership_transfers_given": ExportRule(
        include=True, exclude_fields=("initiated_by", "ended_by", "admin_reason", "to_user", "recipient_email")
    ),
    "ownership_transfers_received": ExportRule(
        include=True,
        exclude_fields=(
            "initiated_by",
            "ended_by",
            "admin_reason",
            "from_user",
            "from_user_email",
            "pinned_referral_id",
        ),
    ),
    "ownership_transfers_initiated": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "ownership_transfers_ended": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "billing_profile": ExportRule(include=True),
    "external_identities": ExportRule(include=True),
    "email_changes": ExportRule(include=True),
    "data_export": ExportRule(include=False, reason="export bookkeeping (self-referential)"),
    # --- django / third-party apps ---
    "logentry_set": ExportRule(include=False, reason="admin audit log about arbitrary records"),
    "outstandingtoken_set": ExportRule(include=False, reason="JWT session secrets"),
    "googlessouser": ExportRule(include=True),
    # --- oauth provider (django-oauth-toolkit + our swapped Application model) ---
    # The user's own third-party app registrations are their data: name, description, logo,
    # redirect URIs, allowed scopes. ``client_secret`` is excluded — it is only a hash, but
    # shipping credential material in a user-downloadable archive is indefensible either way.
    "oauth_oauthapplication": ExportRule(include=True, exclude_fields=("client_secret",)),
    "oauth2_provider_accesstoken": ExportRule(include=False, reason=_EXCLUDED_OAUTH_CREDENTIAL),
    "oauth2_provider_refreshtoken": ExportRule(include=False, reason=_EXCLUDED_OAUTH_CREDENTIAL),
    "oauth2_provider_idtoken": ExportRule(include=False, reason=_EXCLUDED_OAUTH_CREDENTIAL),
    "oauth2_provider_grant": ExportRule(include=False, reason=_EXCLUDED_OAUTH_CREDENTIAL),
    # Device-code grant is out of scope (spec), but DOT ships the model, so it still needs a
    # decision on record rather than an absence.
    "oauth2_provider_devicegrant": ExportRule(include=False, reason=_EXCLUDED_OAUTH_CREDENTIAL),
    # --- common ---
    "file_exports": ExportRule(include=False, reason="internal operational record"),
    # --- events: data-subject rows ---
    "tickets": ExportRule(include=True, serializer=_serialize_tickets),
    "payments": ExportRule(include=True),
    "rsvps": ExportRule(include=True),
    "checkbox_acceptances": ExportRule(include=True, exclude_fields=("user",)),
    # The organizer notices that the user confirmed for a ticket tier (#2072).
    "day_member_notice_confirmations": ExportRule(include=True, exclude_fields=("user",)),
    "invitations": ExportRule(include=True),
    "event_questionnaire_submissions": ExportRule(include=True),
    "event_bookmarks": ExportRule(include=True),
    "event_series_follows": ExportRule(include=True),
    "organization_follows": ExportRule(include=True),
    "organization_memberships": ExportRule(include=True),
    # The org-kept register rows about the user (#1318); ``created_by`` is the staff actor.
    "membership_records": ExportRule(include=True, serializer=_serialize_membership_records),
    "organization_staff_memberships": ExportRule(include=True),
    "eventwaitlist_set": ExportRule(include=True),
    "waitlist_offers": ExportRule(include=True),
    # ``decided_by`` is the deciding staff member's id — third-party data on the
    # requester's own row (``UserRequestMixin``), so it is stripped here too.
    # The matched blacklist entries are records about other identifiers, so they stay out.
    "whitelist_requests": ExportRule(include=True, exclude_fields=("decided_by", "matched_blacklist_entries")),
    "eventinvitationrequest_set": ExportRule(include=True, exclude_fields=("decided_by",)),
    "organizationmembershiprequest_set": ExportRule(include=True, exclude_fields=("decided_by",)),
    "held_series_passes": ExportRule(include=True),
    "membership_subscriptions": ExportRule(include=True),
    # Per-(user, org) Stripe Customer reference — the user's own identifier,
    # same footing as the stripe ids on payments/membership_subscriptions.
    "customer_profiles": ExportRule(include=True),
    "seat_holds": ExportRule(include=True),
    "attendee_invoices": ExportRule(include=True, serializer=_serialize_attendee_invoices),
    # The buyer's own skipped invoice/credit-note snapshot (#1091). ``resolved_by`` is the
    # organizer who resolved it (third party); the M2M payments/refunds are exported on their own.
    "skipped_fiscal_documents": ExportRule(include=True, serializer=_serialize_skipped_fiscal_documents),
    "sent_contact_messages": ExportRule(include=True),
    "general_preferences": ExportRule(include=True),
    "potluck_items": ExportRule(include=True, serializer=_serialize_claimed_potluck_items),
    "potluckitem_set": ExportRule(include=True, exclude_fields=("assignee",)),
    # --- events: reduced shapes ---
    "owned_organizations": ExportRule(include=True, serializer=_serialize_owned_organizations),
    "member_organizations": ExportRule(
        include=True, serializer=lambda user: _serialize_org_summaries(user, "member_organizations")
    ),
    "staff_organizations": ExportRule(
        include=True, serializer=lambda user: _serialize_org_summaries(user, "staff_organizations")
    ),
    "waitlist": ExportRule(include=True, serializer=_serialize_waitlisted_events),
    # --- events: staff/actor and operational rows ---
    "eventinvitationrequest_decided_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "organizationmembershiprequest_decided_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "checked_in_tickets": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "cancelled_tickets": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "recorded_membership_payments": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "created_membership_records": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "initiated_refunds": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "resolved_fiscal_documents": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "eventtoken_tokens": ExportRule(include=False, reason="operational invite tokens (secret ids)"),
    "organizationtoken_tokens": ExportRule(include=False, reason="operational invite tokens (secret ids)"),
    # Personal membership invitations received: exported without the claim secret (the id) or the issuer.
    "organization_invitations": ExportRule(include=True, serializer=_serialize_organization_invitations),
    "created_announcements": ExportRule(include=False, reason="organization content authored in staff capacity"),
    "blacklist_entries": ExportRule(include=False, reason=_EXCLUDED_MODERATION),
    "organizer_notes": ExportRule(include=False, reason=_EXCLUDED_ORGANIZER_NOTE),
    "visible_attendees": ExportRule(include=False, reason="cross-user visibility flags (third-party linkage)"),
    "visible_to": ExportRule(include=False, reason="cross-user visibility flags (third-party linkage)"),
    # --- notifications ---
    "notifications": ExportRule(include=False, reason="transient rendered notifications; preferences are exported"),
    "notification_preferences": ExportRule(include=True, serializer=_serialize_notification_preferences),
    # --- questionnaires ---
    "questionnaire_submissions": ExportRule(
        include=True, serializer=lambda user: _serialize_questionnaire_data(user.id)["questionnaire_submissions"]
    ),
    "questionnaire_files": ExportRule(include=True),
    "questionnaireevaluation_set": ExportRule(include=False, reason="evaluations authored about other users"),
    # --- telegram ---
    "telegram_users": ExportRule(include=True),
    # --- hidden relations (``related_name='+'``) -------------------------------
    # These have no accessor on the user (they all report ``'+'``), so they are
    # keyed ``<app_label>.<model>.<field>`` and can only ever be excluded — but
    # they still need a decision on record, because a hidden FK is exactly how a
    # model sneaks past the allowlist.
    # Auth plumbing: group/permission assignments are access control, not
    # personal data, and are absent from the profile section for the same reason.
    "accounts.reveluser_groups.reveluser": ExportRule(include=False, reason="Django auth group assignment"),
    "accounts.reveluser_user_permissions.reveluser": ExportRule(
        include=False, reason="Django auth permission assignment"
    ),
    # Actor side of moderation/decision rows: these name the user as the staff
    # member who banned/blacklisted/decided *about somebody else*. (The
    # data-subject side of each lives under its own accessor — ``global_bans``,
    # ``blacklist_entries``, ``whitelist_requests`` — with its own rule above.)
    "accounts.globalban.created_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "events.blacklist.created_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "events.organizationusernote.updated_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "events.membershiprecord.duplicate_claimant": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "events.whitelistrequest.decided_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "accounts.referralapplication.decided_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    # simple-history: ``history_user`` is the editor, ``user``/``recorded_by``
    # mirror the live row's own FKs.
    "common.historicallegal.history_user": ExportRule(include=False, reason=_EXCLUDED_HISTORY_ACTOR),
    "common.historicalsitesettings.history_user": ExportRule(include=False, reason=_EXCLUDED_HISTORY_ACTOR),
    "events.historicalmembershipsubscriptionplan.history_user": ExportRule(
        include=False, reason=_EXCLUDED_HISTORY_ACTOR
    ),
    "events.historicalmembershipsubscription.history_user": ExportRule(include=False, reason=_EXCLUDED_HISTORY_ACTOR),
    "events.historicalmembershipsubscription.user": ExportRule(include=False, reason=_EXCLUDED_HISTORY_MIRROR),
    "events.historicalmembershippayment.history_user": ExportRule(include=False, reason=_EXCLUDED_HISTORY_ACTOR),
    "events.historicalmembershippayment.recorded_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "events.historicalcustomerprofile.history_user": ExportRule(include=False, reason=_EXCLUDED_HISTORY_ACTOR),
    "events.historicalcustomerprofile.user": ExportRule(include=False, reason=_EXCLUDED_HISTORY_MIRROR),
    "webhooks.historicaldestination.history_user": ExportRule(include=False, reason=_EXCLUDED_HISTORY_ACTOR),
    "webhooks.destination.attendee_names_enabled_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
    "webhooks.historicaldestination.attendee_names_enabled_by": ExportRule(include=False, reason=_EXCLUDED_THIRD_PARTY),
}

# Data about the user that is not a direct reverse relation (depth 2).
EXTRA_SECTIONS: dict[str, _Serializer] = {
    "referral_payouts": _serialize_referral_payouts,
    "referral_payout_statements": _serialize_referral_payout_statements,
    "attendee_invoice_credit_notes": _serialize_attendee_invoice_credit_notes,
    "membership_payments": _serialize_membership_payments,
    "email_suppression": _serialize_email_suppression,
}


def get_user_reverse_relations() -> dict[str, OneToOneRel | ManyToOneRel | ManyToManyRel]:
    """Map registry key → reverse relation for every relation on ``RevelUser``.

    ``include_hidden=True`` is what makes the allowlist airtight: a FK declared
    with ``related_name='+'`` (simple-history mirrors, actor columns, auth
    through-tables) is invisible to a plain ``get_fields()`` and would otherwise
    never reach an export decision.

    Hidden relations all report the same useless accessor (``'+'``), so they are
    keyed ``<app_label>.<model>.<field>`` instead. They have no attribute on the
    user, hence no way to be serialized — the registry may only exclude them.
    """
    relations: dict[str, OneToOneRel | ManyToOneRel | ManyToManyRel] = {}
    for field in RevelUser._meta.get_fields(include_hidden=True):
        if not (isinstance(field, (OneToOneRel, ManyToOneRel, ManyToManyRel)) and field.related_model):
            continue
        if field.hidden:
            related_model = field.related_model
            relations[f"{related_model._meta.label_lower}.{field.field.name}"] = field
            continue
        accessor = field.get_accessor_name()
        if accessor:
            relations[accessor] = field
    return relations


def _serialize_related_objects(user: RevelUser) -> dict[str, t.Any]:
    """Serialize the allowlisted related objects for a user.

    Args:
        user: The user whose related objects to serialize

    Returns:
        Dictionary with all related object data
    """
    export_data: dict[str, t.Any] = {}

    for accessor, rel in get_user_reverse_relations().items():
        rule = EXPORT_RULES.get(accessor)
        if rule is None:
            # Default-deny: a relation without an export decision is skipped.
            # The registry guard test fails first, so this only triggers if a
            # migration lands without its export entry.
            logger.warning("gdpr_export_unmapped_relation", accessor=accessor)
            continue
        if not rule.include:
            continue

        if rule.serializer is not None:
            export_data[accessor] = rule.serializer(user)
            continue

        value = getattr(user, accessor, None)
        if value is None:
            continue
        if isinstance(rel, OneToOneRel):
            export_data[accessor] = _dump(value, exclude=rule.exclude_fields)
        else:
            export_data[accessor] = [_dump(obj, exclude=rule.exclude_fields) for obj in value.all()]

    for section, serializer in EXTRA_SECTIONS.items():
        export_data[section] = serializer(user)

    return export_data


def _stale_export_cleanup(user_id: str, storage: Storage, file_name: str) -> t.Callable[[], None]:
    """A named on-commit callback that deletes the ZIP of an earlier export (its emailed link would still work)."""

    def delete_stale_export_file() -> None:
        try:
            storage.delete(file_name)
        except Exception:
            logger.error("gdpr_stale_export_file_delete_failed", user_id=user_id)

    return delete_stale_export_file


def generate_user_data_export(user: RevelUser) -> UserDataExport:
    """Generate a data export for a user."""
    logger.info("gdpr_export_started", user_id=str(user.id))

    export: UserDataExport | None = None
    previous_file: str | None = None
    written_file: str | None = None
    try:
        export, created = UserDataExport.objects.get_or_create(user=user)
        if created:
            logger.info("gdpr_export_created", user_id=str(user.id), export_id=str(export.id))

        export.status = UserDataExport.UserDataExportStatus.PROCESSING
        export.save(update_fields=["status"])

        # 1. Serialize user profile fields
        user_fields = {
            f.name: getattr(user, f.name)
            for f in user._meta.fields
            if f.name not in ["password", "totp_secret_encrypted", "totp_secret"]
        }
        export_data = {"profile": user_fields}

        # 2. Serialize related objects
        export_data.update(_serialize_related_objects(user))

        # 3. Sanitize dict keys (stdlib json rejects some key types) and serialize
        sanitized_data = _sanitize_dict_keys(export_data)
        json_bytes = json.dumps(
            sanitized_data,
            default=_default_serializer,
            indent=2,  # Pretty print with 2-space indent
            ensure_ascii=False,  # Emit UTF-8 as-is, like orjson did
        ).encode("utf-8")

        # 4. Create a ZIP archive in memory
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
            zip_file.writestr("revel_user_data.json", json_bytes)

        zip_buffer.seek(0)

        # 5. Save the ZIP to the model's FileField
        previous_file = export.file.name if export.file else None
        # A new name for each export: a signed link to an earlier ZIP must never open a later one. 16 hex
        # characters: the full path stays inside the 100 characters of the file field.
        export.file.save(f"revel_export_{user.id}_{uuid4().hex[:16]}.zip", ContentFile(zip_buffer.read()), save=False)
        written_file = export.file.name
        export.status = UserDataExport.UserDataExportStatus.READY
        export.completed_at = timezone.now()
        export.save(update_fields=["status", "file", "completed_at"])
        if previous_file and previous_file != export.file.name:
            # One ZIP for each account: the storage gives a repeated export a new name, and only the file
            # that the row names is deleted later (the 7-day sweep, the account deletion).
            transaction.on_commit(_stale_export_cleanup(str(user.id), export.file.storage, previous_file), robust=True)

        logger.info(
            "gdpr_export_completed",
            user_id=str(user.id),
            export_id=str(export.id),
            file_size_bytes=export.file.size,
            data_categories=list(export_data.keys()),
        )
        return export

    except Exception as e:
        logger.error(
            "gdpr_export_failed",
            user_id=str(user.id),
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        if export and written_file and written_file != previous_file:
            # The row will not name the new ZIP (the caller rolls back, or the status is FAILED): delete it now,
            # or nothing can find it later.
            _stale_export_cleanup(str(user.id), export.file.storage, written_file)()
        if export:
            export.status = UserDataExport.UserDataExportStatus.FAILED
            export.save(update_fields=["status"])
        raise


# ---------------------------------------------------------------------------
# Erasure (Art. 17) — simple-history mirrors
# ---------------------------------------------------------------------------


def _user_foreign_keys(model: type[Model]) -> list[ForeignKey[t.Any]]:
    """Every FK on ``model`` that points at ``RevelUser``."""
    return [f for f in model._meta.fields if isinstance(f, ForeignKey) and f.related_model is RevelUser]


def purge_user_history(user_id: UUID) -> dict[str, int]:
    """Erase a deleted user's traces from every ``django-simple-history`` table.

    Historical mirrors declare their FKs ``db_constraint=False,
    on_delete=DO_NOTHING``, so ``user.delete()`` never reaches them — and
    simple-history's ``post_delete`` hook makes it worse by *writing a fresh
    deletion row* for every live row the cascade removes, each still carrying
    the user's pk alongside the Stripe customer/subscription/payment-intent ids,
    amounts and notes it mirrored. This must therefore run **after**
    ``user.delete()``, or the cascade re-creates what it just removed.

    Each user FK follows its concrete counterpart's rule, so the mirror can
    never be more permissive than the live table: ``CASCADE`` ⇒ drop the
    historical row; anything else — an actor column such as ``recorded_by``, or
    simple-history's own ``history_user`` — ⇒ null just that column, leaving
    other data subjects' history intact.

    Args:
        user_id: pk of the erased user.

    Returns:
        ``{"deleted": n, "anonymized": n}`` row counts, for the erasure log.
    """
    # Only *direct* user FKs are followed here. A historical model that reaches
    # the user through another table (``MembershipPayment`` → ``subscription``)
    # is covered at the source instead: it is registered
    # ``HistoricalRecords(cascade_delete_history=True)``, so its mirror is
    # dropped by the live cascade rather than left behind a dangling FK. Any
    # future transitively-linked history model needs the same flag.
    deleted = 0
    anonymized = 0
    for model in list(registered_models.values()):
        if not hasattr(model._meta, "simple_history_manager_attribute"):
            continue  # m2m through-model registered without its own history manager
        history_model = get_history_manager_for_model(model).model
        concrete_fields = {f.name: f for f in _user_foreign_keys(model)}
        cascade_filter = Q()
        actor_attnames = []
        for field in _user_foreign_keys(history_model):
            concrete = concrete_fields.get(field.name)
            if concrete is not None and concrete.remote_field.on_delete is CASCADE:
                cascade_filter |= Q(**{field.attname: user_id})
            else:
                actor_attnames.append(field.attname)
        if cascade_filter:
            deleted += history_model.objects.filter(cascade_filter).delete()[0]
        for attname in actor_attnames:
            # One UPDATE per column: a row may name the erased user in one
            # column and somebody else in another.
            anonymized += history_model.objects.filter(**{attname: user_id}).update(**{attname: None})

    logger.info("gdpr_history_purged", user_id=str(user_id), deleted=deleted, anonymized=anonymized)
    return {"deleted": deleted, "anonymized": anonymized}
