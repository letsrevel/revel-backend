import typing as t
import uuid
from collections import Counter
from datetime import datetime
from uuid import UUID

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.gis.db import models
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db.models import Prefetch, Q, Value
from django.utils.translation import gettext_lazy as _
from pydantic import BaseModel, ConfigDict, Field, PlainSerializer
from pydantic import ValidationError as PydanticValidationError

from accounts.models import Referral, RevelUser
from common.fields import MarkdownField
from common.models import BillingPostalAddressMixin, StripeConnectMixin, TagAssignment, TaggableMixin, TimeStampedModel
from events.utils.branding import OrganizationBranding
from events.utils.faq import clean_faq
from events.utils.small_business import SmallBusinessScheme
from events.utils.visibility import get_excluded_org_ids, get_valid_member_org_ids

from .mixins import (
    IMAGE_PATH_FIELDS,
    LocationMixin,
    LogoCoverValidationMixin,
    SlugFromNameMixin,
    SocialMediaMixin,
    TokenMixin,
    VisibilityMixin,
)

ALLOWED_MEMBERSHIP_REQUEST_METHODS = ["telegram", "email", "webform"]  # kept for backwards compatibility


def _validate_membership_request_methods(value: list[str]) -> None:
    pass  # kept for backwards compatibility


class OrgTractionRow(t.NamedTuple):
    """A single ranked row in the 'top organizations by traction' leaderboard."""

    organization_id: UUID
    name: str
    distinct_users: int


class OrganizationQuerySet(models.QuerySet["Organization"]):
    def with_tags(self) -> t.Self:
        """Prefetch tags and related tag objects for max performance."""
        return self.prefetch_related(
            Prefetch(
                "tags",  # the GenericRelation on Event
                queryset=TagAssignment.objects.select_related("tag"),
                to_attr="prefetched_tagassignments",  # Optional: if you want to use a custom attribute
            )
        )

    def with_city(self) -> t.Self:
        """Select the city as well."""
        return self.select_related("city")

    def for_user(self, user: RevelUser | AnonymousUser, allowed_ids: list[UUID] | None = None) -> t.Self:
        """Get queryset for user using a high-performance UNION-based strategy.

        Avoid slow, multi-JOIN queries.

        Membership status handling:
        - BANNED/blacklisted users: Cannot see the organization at all, whatever branch would
          otherwise grant access (public, membership, staff, ``allowed_ids``), unless they own it
        - CANCELLED users: Treated as if they have no membership
        - PAUSED/ACTIVE users: Can see organizations based on visibility rules
        """
        is_allowed_special = Q(id__in=allowed_ids) if allowed_ids else Q()

        # --- Fast paths for special users ---
        if user.is_superuser or user.is_staff:
            return self.all()
        if user.is_anonymous:
            # UNLISTED orgs are accessible like PUBLIC (e.g. via direct link);
            # discovery listings use discoverable_for_user() to hide them.
            return self.filter(Q(visibility__in=Organization.Visibility.publicly_accessible()) | is_allowed_special)

        # --- Check if user is banned or blacklisted from any organization ---
        # If a user is banned/blacklisted, they cannot see the organization at all (applied at the end)
        excluded_org_ids = get_excluded_org_ids(user)

        # --- "Gather-then-filter" strategy for standard users ---

        # 1. Gather IDs from all distinct sources of visibility.

        # A) Publicly accessible organizations (PUBLIC + UNLISTED).
        #    UNLISTED orgs are accessible like PUBLIC ones (e.g. via direct link),
        #    but are filtered out from discovery listings by discoverable_for_user().
        public_orgs_qs = self.filter(visibility__in=Organization.Visibility.publicly_accessible()).values("id")

        # B) Organizations the user owns
        owned_orgs_qs = self.filter(owner=user).values("id")

        # C) Organizations where the user is a staff member
        staff_orgs_qs = self.filter(staff_members=user).values("id")

        # D) Restricted organizations where the user is a valid member (not cancelled, not banned)
        member_orgs_qs = self.filter(
            visibility__in=[Organization.Visibility.MEMBERS_ONLY, Organization.Visibility.PRIVATE],
            id__in=get_valid_member_org_ids(user),
        ).values("id")

        # 2. Combine the querysets of IDs using UNION.
        # This is extremely fast and efficiently handled by the database.
        visible_org_ids_qs = public_orgs_qs.union(owned_orgs_qs, staff_orgs_qs, member_orgs_qs)

        # 3. Filter the main queryset using the gathered IDs.
        # This final query is very fast as it filters on the primary key.
        qs = self.filter(Q(id__in=visible_org_ids_qs) | is_allowed_special)

        # 4. A ban/blacklist trumps every branch above; only the owner is exempt
        #    (see events.utils.visibility.not_excluded_q).
        if excluded_org_ids:
            qs = qs.filter(~Q(id__in=excluded_org_ids) | Q(owner=user))
        return qs.distinct()

    def discoverable_for_user(self, user: RevelUser | AnonymousUser, allowed_ids: list[UUID] | None = None) -> t.Self:
        """Get queryset for discovery listings (browse/search).

        Wraps for_user() and additionally hides UNLISTED organizations
        from users who are not the owner or staff of that organization.
        """
        qs = self.for_user(user, allowed_ids)
        if user.is_superuser or user.is_staff:
            return qs
        if user.is_anonymous:
            return qs.exclude(visibility=Organization.Visibility.UNLISTED)
        is_owner_or_staff = Q(owner=user) | Q(staff_members=user)
        return qs.exclude(Q(visibility=Organization.Visibility.UNLISTED) & ~is_owner_or_staff)

    def top_by_traction(self, since: datetime, limit: int = 10) -> list[OrgTractionRow]:
        """Rank organizations by the number of distinct users they reached since ``since``.

        Traction is the count of distinct users who, with an RSVP/ticket
        ``created_at`` on or after ``since``, engaged with any event belonging to
        the organization, where "engaged" means either:

        - an :class:`EventRSVP` with status ``yes`` or ``maybe``, **or**
        - a :class:`Ticket` with status ``active``, ``checked_in`` or ``pending``.

        A user is counted **once per organization** even if they both RSVP'd and
        bought a ticket: the two ``(organization, user)`` pair sets are combined with
        a DB-side ``UNION`` (not ``UNION ALL``), so identical pairs are deduplicated
        in PostgreSQL before they reach Python.

        Name resolution is scoped to ``self``, so calling this on a filtered queryset
        (e.g. ``Organization.objects.for_user(user)``) restricts the leaderboard to
        the organizations in that queryset. Note that the engagement scan itself is
        global: ``self`` only filters the final org set, so the result is correctly
        scoped even though the RSVP/ticket pair counts are computed across all
        organizations (this keeps the all-orgs dashboard path free of a redundant
        ``organization_id__in`` subquery).

        Performance: the ``UNION`` is deduplicated in the DB, but the per-organization
        count is done in Python via :class:`collections.Counter`. The Counter consumes
        the cursor lazily, so peak app memory is bounded by the number of distinct
        organizations (small); the cost that scales with engagement volume is the
        DB→app transfer of the deduplicated pairs, not memory. This is acceptable for
        a low-frequency admin dashboard. If the transfer ever becomes a bottleneck,
        swap the body for a single raw-SQL ``GROUP BY`` over the ``UNION`` subquery —
        the ``(since, limit)`` signature is the seam, so callers, the dashboard helper,
        the template and the tests stay unchanged.

        Args:
            since: Inclusive lower bound on the RSVP/ticket ``created_at``.
            limit: Maximum number of organizations to return.

        Returns:
            Up to ``limit`` rows, ranked by ``distinct_users`` descending, ties broken
            alphabetically (case-insensitive) by organization name. Organizations with
            zero qualifying users are omitted.
        """
        from events.models import EventRSVP, Ticket

        rsvp_pairs = EventRSVP.objects.filter(
            status__in=[EventRSVP.RsvpStatus.YES, EventRSVP.RsvpStatus.MAYBE],
            created_at__gte=since,
        ).values_list("event__organization_id", "user_id")
        ticket_pairs = Ticket.objects.filter(
            status__in=[
                Ticket.TicketStatus.ACTIVE,
                Ticket.TicketStatus.CHECKED_IN,
                Ticket.TicketStatus.PENDING,
            ],
            created_at__gte=since,
        ).values_list("event__organization_id", "user_id")

        # UNION (the default, not UNION ALL) deduplicates identical (org, user) rows in
        # the DB, so a user who both RSVP'd and bought a ticket for the same org is
        # counted once. Counting per org happens here because Django cannot apply a
        # GROUP BY on top of a .union() queryset.
        counts: Counter[UUID] = Counter(org_id for org_id, _user_id in rsvp_pairs.union(ticket_pairs))
        if not counts:
            return []

        names: dict[UUID, str] = dict(self.filter(id__in=list(counts)).values_list("id", "name"))
        rows = [
            OrgTractionRow(organization_id=org_id, name=names[org_id], distinct_users=count)
            for org_id, count in counts.items()
            if org_id in names
        ]
        rows.sort(key=lambda row: (-row.distinct_users, row.name.casefold()))
        return rows[:limit]


class OrganizationManager(models.Manager["Organization"]):
    def get_queryset(self) -> OrganizationQuerySet:
        """Get base queryset."""
        return OrganizationQuerySet(self.model, using=self._db)

    def for_user(self, user: RevelUser | AnonymousUser, allowed_ids: list[UUID] | None = None) -> OrganizationQuerySet:
        """Get queryset for user."""
        return self.get_queryset().for_user(user, allowed_ids)

    def discoverable_for_user(
        self, user: RevelUser | AnonymousUser, allowed_ids: list[UUID] | None = None
    ) -> OrganizationQuerySet:
        """Get queryset for discovery listings."""
        return self.get_queryset().discoverable_for_user(user, allowed_ids)

    def with_tags(self) -> OrganizationQuerySet:
        """Returns a queryset prefetching tags."""
        return self.get_queryset().with_tags()

    def with_city(self) -> OrganizationQuerySet:
        """Returns a queryset with city."""
        return self.get_queryset().with_city()

    def full(self) -> OrganizationQuerySet:
        """Returns a queryset prefetching the full organizations."""
        return self.get_queryset().with_city().with_tags()

    def top_by_traction(self, since: datetime, limit: int = 10) -> list[OrgTractionRow]:
        """Rank organizations by distinct users reached since ``since`` (see queryset method)."""
        return self.get_queryset().top_by_traction(since=since, limit=limit)


class Organization(
    TaggableMixin,
    SlugFromNameMixin,
    TimeStampedModel,
    VisibilityMixin,
    LocationMixin,
    LogoCoverValidationMixin,
    SocialMediaMixin,
    StripeConnectMixin,
    BillingPostalAddressMixin,
):
    # ``private`` is not an org visibility (#1882): for an org it meant members-only, so the default keeps that
    # meaning for orgs made outside the API. The API creates new orgs staff-only (``create_organization``).
    visibility = models.CharField(
        choices=[
            choice for choice in VisibilityMixin.Visibility.choices if choice[0] != VisibilityMixin.Visibility.PRIVATE
        ],
        max_length=20,
        db_index=True,
        default=VisibilityMixin.Visibility.MEMBERS_ONLY,
    )

    class OrganizationRole(models.TextChoices):
        """A person's role in the organization, as the attendee list shows it."""

        OWNER = "owner", "Owner"
        STAFF = "staff", "Staff"

    class InvoicingMode(models.TextChoices):
        """Attendee invoicing mode."""

        NONE = "none", "None"
        HYBRID = "hybrid", "Hybrid (draft + manual send)"
        AUTO = "auto", "Auto (generate + send)"

    class ContactMethod(models.TextChoices):
        """How non-members can reach the organization."""

        NONE = "none", "None"
        EMAIL = "email", "Email"
        FORM = "form", "Form"

    class RevenueReportCadence(models.TextChoices):
        """Cadence for scheduled revenue & VAT report delivery."""

        NONE = "none", "None"
        QUARTERLY = "quarterly", "Quarterly"
        MONTHLY = "monthly", "Monthly"

    name = models.CharField(max_length=255, unique=True)
    slug = models.SlugField(max_length=255, unique=True)
    description = MarkdownField(null=True, blank=True)
    faq = models.JSONField(
        default=list,
        blank=True,
        db_default=Value([], output_field=models.JSONField()),
        help_text="Ordered list of FAQ entries (question, markdown answer). Public, like the description.",
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_organizations",
    )
    referral = models.ForeignKey(
        Referral,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="pinned_organizations",
        help_text=(
            "The referral that earns revenue share on this organization. Pinned from the creator's referral; "
            "an ownership change does not move it."
        ),
    )
    staff_members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="staff_organizations",
        through="events.OrganizationStaff",
        blank=True,
    )
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="member_organizations",
        through="events.OrganizationMember",
        blank=True,
    )
    platform_fee_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=settings.DEFAULT_PLATFORM_FEE_PERCENT,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="The percentage platform fee Revel takes on ticket sales for this organization.",
    )
    platform_fee_fixed = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=settings.DEFAULT_PLATFORM_FEE_FIXED,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="The fixed platform fee for this organization.",
    )
    # VAT / billing information
    vat_id = models.CharField(
        max_length=20,
        blank=True,
        default="",
        db_index=True,
        help_text="EU VAT identification number including country prefix (e.g., IT12345678901).",
    )
    vat_country_code = models.CharField(
        max_length=2,
        blank=True,
        default="",
        help_text="ISO 3166-1 alpha-2 country code for VAT purposes.",
    )
    vat_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Default VAT rate for ticket sales (e.g., 22.00 for 22%).",
    )
    vat_exemption_reason = models.CharField(max_length=255, blank=True, default="", db_default="")
    vat_id_validated = models.BooleanField(
        default=False,
        help_text="Whether the VAT ID has been validated via VIES.",
    )
    vat_id_validated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the VAT ID was last validated via VIES.",
    )
    vies_request_identifier = models.CharField(
        max_length=50,
        blank=True,
        default="",
        help_text="VIES request identifier from the last validation (compliance audit trail).",
    )
    # Organizers without an EU VAT ID (#1244; see events.utils.small_business): BT-32 tax number and scheme.
    tax_registration_number = models.CharField(max_length=32, blank=True, default="", db_default="")
    small_business_scheme = models.CharField(
        max_length=12, choices=SmallBusinessScheme, default=SmallBusinessScheme.NONE, db_default="none"
    )
    billing_address = models.TextField(
        blank=True,
        default="",
        help_text="Organization billing address for invoicing.",
    )
    billing_email = models.EmailField(
        blank=True,
        default="",
        help_text="Email address for invoice delivery and the attendee-invoice BCC copy. When empty, the "
        "invoice copy falls back to the contact email only if it is verified.",
    )
    billing_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Legal entity name for invoicing (e.g., company or individual name as registered)."
            " Falls back to the organization name if empty."
        ),
    )

    # Attendee invoicing
    invoicing_mode = models.CharField(
        max_length=10,
        choices=InvoicingMode.choices,
        default=InvoicingMode.NONE,
        help_text="Attendee invoicing mode: none, hybrid (draft + manual send), or auto (generate + send).",
    )

    # Revenue report delivery
    revenue_report_cadence = models.CharField(
        max_length=10,
        choices=RevenueReportCadence.choices,
        default=RevenueReportCadence.NONE,
        help_text="Cadence for emailed revenue & VAT reports. Requires billing_email when not 'none'.",
    )
    last_revenue_report_sent_period = models.CharField(
        max_length=16,
        blank=True,
        default="",
        help_text="Last period for which a revenue report was sent (e.g. '2024-Q1' or '2024-03').",
    )

    # Membership subscriptions
    membership_grace_period_days = models.PositiveIntegerField(
        default=7,
        help_text=_("Days a PAST_DUE subscription stays valid before expiring."),
    )
    membership_subscription_revival_window_days = models.PositiveIntegerField(
        default=30,
        help_text=_(
            "Days after subscription expiry during which a member can revive in place. "
            "Set to 0 to disable revival entirely."
        ),
    )
    membership_refund_policy = MarkdownField(blank=True, default="")
    membership_payment_instructions = MarkdownField(blank=True, default="", db_default="")

    accept_membership_requests = models.BooleanField(default=False)
    contact_email = models.EmailField(blank=True, null=True)
    contact_email_verified = models.BooleanField(default=False)
    attribution = models.JSONField(
        null=True,
        blank=True,
        help_text="Campaign tags (utm_source/medium/campaign/content) the owner arrived with, "
        "as sent by the create-organization payload (#1075). Null when the URL carried none. Never updated.",
    )
    contact_method = models.CharField(
        max_length=10,
        choices=ContactMethod.choices,
        default=ContactMethod.NONE,
        help_text=(
            "How non-members can reach the organization: NONE hides contact info; "
            "EMAIL exposes the verified contact_email; FORM enables the in-platform contact form."
        ),
    )

    default_membership_questionnaire = models.ForeignKey(
        "events.OrganizationQuestionnaire",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="default_for_organizations",
        # Must be a string literal to avoid circular import — keep in sync with
        # OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP.
        limit_choices_to={"questionnaire_type": "membership"},
        help_text=_("Default membership questionnaire applied to all tiers (overridable per tier)."),
    )
    default_requires_membership_approval = models.BooleanField(
        default=False,
        help_text=_("When True, every membership application requires manual staff approval."),
    )
    requires_full_profile = models.BooleanField(
        default=False,
        db_default=False,
        help_text=_("When True, people need a profile picture, pronouns and a name before they can become members."),
    )

    # White-label custom domain (#1148). ``custom_domain_enabled`` is the platform-admin gate (Django admin
    # only, never in an API edit schema). ``custom_domain`` is a denormalized copy of the ACTIVE
    # ``OrganizationDomain`` hostname so schemas read a column instead of querying; only
    # ``events.service.custom_domain_service`` writes it.
    # ``db_default`` (here and on ``branding``): a pod still on the previous release inserts organizations
    # without these columns during a rolling deploy, which would otherwise hit NOT NULL.
    custom_domain_enabled = models.BooleanField(
        default=False,
        db_default=False,
        help_text=_(
            "Platform gate: allows requesting, activating, resolving and advertising a custom domain "
            "for this organization."
        ),
    )
    custom_domain = models.CharField(
        max_length=253,
        null=True,
        blank=True,
        unique=True,
        editable=False,
        help_text=_("Hostname of the active custom domain. Maintained by the domain service; do not edit."),
    )

    # Org-owned presentation choices (#1149), validated by ``OrganizationBranding`` in clean().
    # Files, custom_domain and platform-admin flags are never stored here.
    branding = models.JSONField(
        default=dict,
        db_default=Value({}, output_field=models.JSONField()),
        blank=True,
        help_text=_("Presentation settings chosen by the organization, such as brand colors."),
    )

    objects = OrganizationManager()

    class Meta:
        ordering = ["name"]

    def save(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Pin the creator's referral on create, so referral payouts survive a later ownership change."""
        if self._state.adding and self.referral_id is None:
            self.referral = Referral.objects.filter(referred_user_id=self.owner_id).first()
        super().save(*args, **kwargs)

    def cascaded_image_paths(self) -> list[str]:
        """The image paths of the events and series that the organization delete removes by cascade."""
        from .event import Event
        from .event_series import EventSeries

        paths: list[str] = []
        for model in (EventSeries, Event):  # series before events, the order of a series delete
            # Locked, so a thumbnail write on a child cannot replace a path after this read.
            rows = (
                model.objects.select_for_update(no_key=True).filter(organization=self).values_list(*IMAGE_PATH_FIELDS)
            )
            paths += [name for row in rows for name in row if name]
        return paths

    def __str__(self) -> str:
        return self.name

    def billing_address_text(self) -> str:
        """Return the billing address as one line for platform invoices and the online-sales gate.

        The legacy free-text ``billing_address`` wins when set. Otherwise the structured address is used,
        but only once complete; an incomplete one yields ``""``.

        Returns:
            The stripped legacy address, the complete structured address joined with ", ", or "".
        """
        legacy = self.billing_address.strip()
        if legacy:
            return legacy
        address = self.billing_postal_address()
        return ", ".join(address.display_lines()) if address.is_complete else ""

    def clean(self) -> None:
        """Validate contact_method invariants and the default membership questionnaire.

        Setting contact_method to EMAIL or FORM requires a verified contact_email.
        Service-layer callers should enforce the same rule, but this safety net
        guarantees the invariant when models are saved via admin or other paths.

        Additionally validates that ``default_membership_questionnaire`` (when set)
        belongs to this organization and is of type ``MEMBERSHIP``. ``limit_choices_to``
        is admin-only and not enforced on direct ORM ``save()``, so this check matters.

        Also validates ``branding`` against :class:`~events.utils.branding.OrganizationBranding`
        and stores its normalized form (uppercase hex colors, defaults filled in). The ``faq`` list is
        validated and stored with sanitized answers.
        """
        super().clean()
        self.faq = clean_faq(self.faq)
        try:
            self.branding = OrganizationBranding.model_validate(self.branding or {}).model_dump(mode="json")
        except PydanticValidationError:
            raise DjangoValidationError(
                {
                    "branding": _(
                        "Invalid branding. Colors must be 6-digit hex values, for example #8C3CDD, "
                        "and unknown settings are not allowed."
                    )
                }
            ) from None
        if self.contact_method != self.ContactMethod.NONE and not (self.contact_email and self.contact_email_verified):
            raise DjangoValidationError(
                {
                    "contact_method": _(
                        "A verified contact email is required to enable a contact method other than NONE."
                    )
                }
            )
        if self.default_membership_questionnaire_id and self.pk:
            # Lazy import to avoid circular dependency: questionnaire.py imports organization.py.
            from .questionnaire import OrganizationQuestionnaire

            oq = self.default_membership_questionnaire
            if oq is not None and oq.organization_id != self.pk:
                raise DjangoValidationError(
                    {
                        "default_membership_questionnaire": _(
                            "Default membership questionnaire must belong to this organization."
                        )
                    }
                )
            if oq is not None and oq.questionnaire_type != OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP:
                raise DjangoValidationError(
                    {"default_membership_questionnaire": _("Membership questionnaire must be of type MEMBERSHIP.")}
                )

    def is_owner_or_staff(self, user: RevelUser) -> bool:
        """Check if user is the organization owner or a staff member."""
        return self.owner_id == user.id or OrganizationStaff.objects.filter(organization=self, user_id=user.id).exists()

    def has_org_permission(self, user_id: UUID, action: str, event_id: UUID | None = None) -> bool:
        """Check if user has a specific permission on this organization.

        The owner is always allowed. A staff member is checked against the default permission map.
        With ``event_id``, a permission that the staff member's override for that event names decides instead.
        Override keys are strings, so the id is converted here.
        """
        if self.owner_id == user_id:
            return True
        if staff := OrganizationStaff.objects.filter(organization=self, user_id=user_id).first():
            return staff.has_permission(action, str(event_id) if event_id else None)
        return False


# Canonical set of staff-permission keys. Every ``PermissionMap`` field below must appear
# here (and vice versa) so that ``OrganizationPermission("...")`` and the other map-resolving
# permission classes only accept real keys — a bogus key can never be granted, so it would
# silently deny all non-owner staff (see #683). The two are kept in sync by a unit test.
PermissionKey = t.Literal[
    "view_organization_details",
    "create_event",
    "create_event_series",
    "edit_event_series",
    "delete_event_series",
    "edit_event",
    "delete_event",
    "open_event",
    "manage_tickets",
    "close_event",
    "manage_event",
    "check_in_attendees",
    "invite_to_event",
    "edit_organization",
    "manage_members",
    "manage_potluck",
    "create_questionnaire",
    "edit_questionnaire",
    "delete_questionnaire",
    "evaluate_questionnaire",
    "send_announcements",
    "manage_subscriptions",
    "manage_polls",
    "manage_webhooks",
]


class PermissionMap(BaseModel):
    view_organization_details: bool = True
    create_event: bool = False
    create_event_series: bool = False
    edit_event_series: bool = False
    delete_event_series: bool = False
    edit_event: bool = True
    delete_event: bool = False
    open_event: bool = True
    manage_tickets: bool = True
    close_event: bool = True
    manage_event: bool = True
    check_in_attendees: bool = True
    invite_to_event: bool = True
    edit_organization: bool = False
    manage_members: bool = False
    manage_potluck: bool = False
    create_questionnaire: bool = False
    edit_questionnaire: bool = False
    delete_questionnaire: bool = False
    evaluate_questionnaire: bool = True
    send_announcements: bool = False
    manage_subscriptions: bool = True
    manage_polls: bool = False
    manage_webhooks: bool = False  # Organization webhook destinations (session-only, no OAuth scope)


class EventPermissionOverrides(t.TypedDict, total=False):
    """The rights of a staff member that differ for one event. A right that is left out follows ``default``."""

    # A ``TypedDict`` and not a model, so a right that is left out stays absent in the stored value and in the
    # response (#2137). A model would fill it with its own default.
    # Without its own config, it inherits ``extra="forbid"``: a stored right that is later removed would break reads.
    __pydantic_config__ = ConfigDict(extra="ignore")  # type: ignore[misc]

    view_organization_details: bool
    create_event: bool
    create_event_series: bool
    edit_event_series: bool
    delete_event_series: bool
    edit_event: bool
    delete_event: bool
    open_event: bool
    manage_tickets: bool
    close_event: bool
    manage_event: bool
    check_in_attendees: bool
    invite_to_event: bool
    edit_organization: bool
    manage_members: bool
    manage_potluck: bool
    create_questionnaire: bool
    edit_questionnaire: bool
    delete_questionnaire: bool
    evaluate_questionnaire: bool
    send_announcements: bool
    manage_subscriptions: bool
    manage_polls: bool
    manage_webhooks: bool


class PermissionsSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default: PermissionMap = Field(default_factory=PermissionMap)
    # String keys in every dump: Ninja dumps a response in python mode, and ``json.dumps`` rejects UUID keys.
    # The key serializer drops the ``uuid`` format from the output schema, so ``json_schema_extra`` restores it.
    event_overrides: dict[t.Annotated[uuid.UUID, PlainSerializer(str)], EventPermissionOverrides] = Field(
        default_factory=dict, json_schema_extra={"propertyNames": {"format": "uuid"}}
    )


def _get_default_permissions() -> dict[str, t.Any]:
    return PermissionsSchema().model_dump(mode="json")


def _validate_permissions(value: dict[str, t.Any]) -> None:
    try:
        PermissionsSchema.model_validate(value)
    except PydanticValidationError as e:
        raise DjangoValidationError(e.errors())


class OrganizationStaff(TimeStampedModel):
    # Not a field. Set before save() to skip the "promoted to staff" notification (ownership transfer, #1668).
    skip_promotion_notice: bool = False

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="staff_memberships",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="organization_staff_memberships",
    )
    permissions = models.JSONField(
        default=_get_default_permissions,
        blank=True,
        validators=[_validate_permissions],
    )

    class Meta:
        constraints = [models.UniqueConstraint(fields=["organization", "user"], name="unique_organization_staff")]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.user_id} @ {self.organization_id} (staff)"

    def has_permission(self, permission: str, event_id: str | None = None) -> bool:
        """Verify if a user has permission to perform this action.

        With ``event_id``, a right that the override of the event names decides. Any other right follows ``default``.
        """
        if event_id:
            override = self.permissions.get("event_overrides", {}).get(event_id, {})
            if permission in override:
                return bool(override[permission])
        return bool(self.permissions.get("default", {}).get(permission, False))


class OrganizationToken(TokenMixin):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="tokens")
    grants_membership = models.BooleanField(default=True)
    grants_staff_status = models.BooleanField(default=False)
    membership_tier = models.ForeignKey(
        "events.MembershipTier",
        on_delete=models.CASCADE,
        related_name="tokens",
        null=True,
        blank=True,
        help_text="Membership tier to assign when claiming this token",
    )
    invitee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="organization_invitations",
        null=True,
        blank=True,
        help_text="Set on a personal membership invitation: only this account can claim the token.",
    )
    invitation_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set on a personal membership invitation: when the invitee was last notified about it.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "invitee"],
                condition=models.Q(invitee__isnull=False),
                name="orgtoken_one_invitation_per_invitee",
            ),
        ]
        indexes = [
            # For listing active tokens by organization
            models.Index(fields=["organization", "expires_at"], name="orgtoken_org_expires"),
            # For listing tokens by organization ordered by creation
            models.Index(fields=["organization", "-created_at"], name="orgtoken_org_created"),
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Token {self.id} for {self.organization_id}"

    def _grants_something_in_db(self) -> bool:
        """Return True for a new row, or a stored row that still grants membership or staff status."""
        if self._state.adding:
            return True
        return OrganizationToken.objects.filter(
            Q(grants_membership=True) | Q(grants_staff_status=True), pk=self.pk
        ).exists()

    def clean(self) -> None:
        """Validate membership tier configuration."""
        super().clean()

        # If grants_membership is True, membership_tier must be set
        if self.grants_membership and not self.membership_tier:
            raise DjangoValidationError({"membership_tier": _("Membership tier is required when granting membership.")})

        # A token that grants neither membership nor staff is not supported (#1735). A row that
        # already grants nothing stays valid (it can still expire); a new row or a change is refused.
        # Same msgid as the token API message (services/organization_service/tokens.py): already translated.
        if not self.grants_membership and not self.grants_staff_status and self._grants_something_in_db():
            raise DjangoValidationError(_("At least one of grants_membership or grants_staff_status must be True."))

        # Lazy: membership.py imports this module.
        from .membership import MembershipTierKind

        if self.membership_tier and self.membership_tier.kind == MembershipTierKind.TEMPORARY:
            raise DjangoValidationError({"membership_tier": _("A temporary tier cannot be granted by a token.")})

        # If membership_tier is set, verify it belongs to the same organization
        if self.membership_tier and self.membership_tier.organization_id != self.organization_id:
            raise DjangoValidationError(
                {"membership_tier": _("Membership tier must belong to the same organization as the token.")}
            )


class OrganizationContactMessage(TimeStampedModel):
    """A message sent to an organization via the public contact form."""

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="contact_messages",
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_contact_messages",
    )
    sender_email_snapshot = models.EmailField()
    subject = models.CharField(max_length=200, blank=True, default="")
    message = models.TextField()

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["organization", "-created_at"])]

    def __str__(self) -> str:
        return f"Contact message {self.pk} for {self.organization_id}"
