"""The organizations of the full-life person, and what happens around events."""

import hashlib
import typing as t
from base64 import urlsafe_b64encode
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import get_access_token_model, get_grant_model

from accounts.models import EmailVerificationReminderTracking, GlobalBan, ImpersonationLog, RevelUser
from api.tests.helpers.viewers import person, staff_with
from api.tests.test_personal_data import stages
from api.tests.test_personal_data.full_life import PASSWORD, Build
from common.models import FileExport
from events.models import (
    Blacklist,
    DayMemberNoticeConfirmation,
    Event,
    EventInvitationRequest,
    EventRSVP,
    EventSeries,
    EventWaitList,
    Organization,
    OrganizationMember,
    OrganizationOwnershipTransfer,
    OrganizationQuestionnaire,
    OrganizationStaff,
    OrganizationToken,
    OwnershipTransferStatus,
    PotluckItem,
    SeatHold,
    Ticket,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
    WhitelistRequest,
)
from events.models.mixins import ResourceVisibility
from events.tests.access_helpers import client_for, make_free_tier
from events.tests.payment_step_helpers import make_series_pass, make_stripe_ready
from events.utils.checkboxes import checkbox_id
from notifications.models import EmailSuppression, Notification
from oauth.models import OAuthApplication
from polls.models import Poll
from questionnaires.models import (
    FileUploadQuestion,
    FreeTextQuestion,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireEvaluation,
    QuestionnaireSubmission,
)


def _organization(build: Build, key: str, **fields: t.Any) -> Organization:
    owner = build.other_person(f"{key}-owner", group="owner")
    values: dict[str, t.Any] = {"visibility": Organization.Visibility.PUBLIC, **fields}
    organization = Organization.objects.create(name=f"mk-org-{key}", slug=f"mk-org-{key}", owner=owner, **values)
    build.organizations[key] = organization
    return organization


def make_staff(build: Build, organization: Organization, *permissions: str) -> RevelUser:
    """A staff member with ``permissions``, whose id and address must never be in the export."""
    member = staff_with(organization, *permissions)
    for field, value in (("id", str(member.pk)), ("email", member.email)):
        name = f"staff-{member.pk}-{field}"
        build.other(name, value)
        build.markers.confirm_stored(name, "accounts.RevelUser", field)
    return member


def make_organizations(build: Build) -> None:
    """The shop that sells, the club the person belongs to, and four organizations that barely know the person."""
    shop = _organization(
        build,
        "shop",
        contact_method=Organization.ContactMethod.FORM,
        contact_email="shop@example.com",
        contact_email_verified=True,
        invoicing_mode=Organization.InvoicingMode.AUTO,
        vat_country_code="AT",
        vat_id="ATU12345678",
        vat_id_validated=True,
        vat_rate=Decimal("20.00"),
        billing_name="Shop Billing",
        billing_address="Ringstrasse 1, 1010 Wien",
        billing_address_line1="Ringstrasse 1",
        billing_postal_code="1010",
        billing_city="Wien",
        billing_country_code="AT",
        billing_email="billing-shop@example.com",
    )
    make_stripe_ready(shop)
    _organization(
        build,
        "club",
        vat_id=build.hidden("club-vat", "ATU77001122"),
        billing_name=build.hidden("club-billing-name"),
        billing_address=build.hidden("club-billing-address"),
        billing_email=build.hidden("club-billing-email", "mk-club-billing-qz@example.com"),
        stripe_account_id=build.hidden("club-stripe-account", "acct_mkclubqz"),
    )
    for name, field in (
        ("club-vat", "vat_id"),
        ("club-billing-name", "billing_name"),
        ("club-billing-address", "billing_address"),
        ("club-billing-email", "billing_email"),
        ("club-stripe-account", "stripe_account_id"),
    ):
        build.markers.confirm_stored(name, "events.Organization", field)
    _organization(build, "quiet")
    _organization(build, "stern")
    _organization(build, "gate")
    _organization(build, "annals")


def tickets(build: Build) -> None:
    """Tickets for the person and a friend, and tickets and an RSVP that staff made."""
    shop = build.organizations["shop"]
    main = stages.event(shop, max_tickets_per_user=2, potluck_open=True)
    build.events["main"] = main
    tier = make_free_tier(main, max_tickets_per_user=2)
    build.ids["main_tier"] = str(tier.pk)
    own_name = f"{build.user.first_name} {build.user.last_name}"
    friend = build.other("friend-guest-name")
    result = build.http(
        build.user,
        "POST",
        "multi_tier_checkout",
        {"items": [{"tier_id": str(tier.pk), "tickets": [{"guest_name": own_name}, {"guest_name": friend}]}]},
        event_id=main.pk,
    )
    assert len(result["tickets"]) == 2, result
    build.markers.confirm_stored("friend-guest-name", "events.Ticket", "guest_name")
    held = Ticket.objects.filter(user=build.user, event=main)
    build.ids["own_ticket"] = str(held.get(guest_name=own_name).pk)
    build.ids["friend_ticket"] = str(held.get(guest_name=friend).pk)

    quiet = build.organizations["quiet"]
    seller = make_staff(build, quiet, "manage_tickets", "manage_event", "invite_to_event", "check_in_attendees")
    seated = stages.event(quiet)
    venue = Venue.objects.create(organization=quiet, name="Hall")
    sector = VenueSector.objects.create(venue=venue, name="Stalls")
    Event.objects.filter(pk=seated.pk).update(venue=venue)
    seat = VenueSeat.objects.create(sector=sector, label="A7", row_label="A", number=7, adjacency_index=0)
    seat_tier = TicketTier.objects.create(
        event=seated,
        name="Stalls",
        price=Decimal("12.00"),
        payment_method=TicketTier.PaymentMethod.AT_THE_DOOR,
        venue=venue,
        sector=sector,
        seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE,
    )
    build.http(
        seller,
        "POST",
        "event_seating_sell",
        {
            "seat_id": str(seat.pk),
            "tier_id": str(seat_tier.pk),
            "payment_method": "at_the_door",
            "email": build.user.email,
        },
        event_id=seated.pk,
    )
    sold = Ticket.objects.get(user=build.user, event=seated)
    build.ids.update({"seated_event": str(seated.pk), "seat": str(seat.pk), "seat_ticket": str(sold.pk)})
    # Staff can only answer for an account that the organization knows: the shop does, after the tickets above.
    host = make_staff(build, shop, "invite_to_event")
    open_evening = stages.event(shop, requires_ticket=False)
    build.http(host, "POST", "create_rsvp", {"user_id": str(build.user.pk), "status": "yes"}, event_id=open_evening.pk)
    build.ids["staff_rsvp_event"] = str(open_evening.pk)


def attendance(build: Build) -> None:
    """An RSVP, invitations, a waitlist place and offer, a seat hold and a questionnaire."""
    shop = build.organizations["shop"]
    staff = make_staff(build, shop, "invite_to_event", "manage_event", "evaluate_questionnaire", "manage_tickets")
    evening = stages.event(
        shop,
        requires_ticket=False,
        accept_rsvp_notes=True,
        checkboxes=[{"text": "mk-box-rules", "required": True}, {"text": "mk-box-photos", "required": False}],
    )
    build.events["rsvp"] = evening
    build.http(
        build.user,
        "POST",
        "rsvp_event",
        {
            "note": build.mine("me-rsvp-note"),
            "checkboxes": [
                {"id": str(checkbox_id("mk-box-rules")), "accepted": True},
                {"id": str(checkbox_id("mk-box-photos")), "accepted": False},
            ],
        },
        event_id=evening.pk,
        answer="yes",
    )

    invited = stages.event(shop, requires_ticket=False)
    build.ids["invited_event"] = str(invited.pk)
    message = build.about_me("about-invitation-message")
    build.http(
        staff,
        "POST",
        "create_direct_invitations",
        {"emails": [build.user.email], "custom_message": message},
        event_id=invited.pk,
    )
    closed = stages.event(
        shop, requires_ticket=False, event_type=Event.EventType.PRIVATE, accept_invitation_requests=True
    )
    build.ids["closed_event"] = str(closed.pk)
    build.http(
        build.user,
        "POST",
        "create_invitation_request",
        {"message": build.mine("me-invitation-request")},
        event_id=closed.pk,
        expect=201,
    )
    # A decision is staff data on the person's own row.
    EventInvitationRequest.objects.filter(event=closed, user=build.user).update(decided_by=staff)

    full = stages.event(shop, requires_ticket=False, max_attendees=1, waitlist_open=True)
    build.ids["full_event"] = str(full.pk)
    build.http(person("seated"), "POST", "rsvp_event", None, event_id=full.pk, answer="yes")
    assert EventRSVP.objects.filter(event=full).count() == 1
    build.http(build.user, "POST", "join_waitlist", None, event_id=full.pk)
    entry = EventWaitList.objects.get(event=full, user=build.user)
    Event.objects.filter(pk=full.pk).update(max_attendees=2)
    offer = build.http(
        staff,
        "POST",
        "create_waitlist_offer",
        {"waitlist_entry_id": str(entry.pk), "expires_at": (timezone.now() + timedelta(days=2)).isoformat()},
        event_id=full.pk,
        expect=201,
    )
    build.ids["waitlist_offer"] = offer["id"]
    hold = SeatHold.objects.create(
        event_id=build.ids["seated_event"],
        seat=VenueSeat.objects.create(
            sector=VenueSeat.objects.get(pk=build.ids["seat"]).sector,
            label="A8",
            row_label="A",
            number=8,
            adjacency_index=1,
        ),
        user=build.user,
        acquired_at=timezone.now(),
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    build.ids["seat_hold"] = str(hold.pk)
    _questionnaire(build, shop, staff)


def _questionnaire(build: Build, shop: Organization, staff: RevelUser) -> None:
    questionnaire = Questionnaire.objects.create(
        name="mk-quiz",
        status=Questionnaire.QuestionnaireStatus.PUBLISHED,
        evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.MANUAL,
        max_attempts=0,
    )
    free = FreeTextQuestion.objects.create(questionnaire=questionnaire, question="mk-question-free")
    choice = MultipleChoiceQuestion.objects.create(questionnaire=questionnaire, question="mk-question-choice")
    option = MultipleChoiceOption.objects.create(question=choice, option="mk-option-blue", is_correct=True)
    photo = FileUploadQuestion.objects.create(questionnaire=questionnaire, question="mk-question-photo")
    link = OrganizationQuestionnaire.objects.create(organization=shop, questionnaire=questionnaire)
    quiz_event = stages.event(shop, requires_ticket=False)
    link.events.add(quiz_event)
    uploaded = build.upload("upload_questionnaire_file", "file", "mk-me-upload-qz.png")
    build.mine("me-upload-name", "mk-me-upload-qz.png")
    build.ids.update({"questionnaire_file": uploaded["id"], "quiz_event": str(quiz_event.pk)})
    build.http(
        build.user,
        "POST",
        "submit_questionnaire",
        {
            "questionnaire_id": str(questionnaire.pk),
            "status": "ready",
            "free_text_answers": [{"question_id": str(free.pk), "answer": build.mine("me-answer")}],
            "multiple_choice_answers": [{"question_id": str(choice.pk), "options_id": [str(option.pk)]}],
            "file_upload_answers": [{"question_id": str(photo.pk), "file_ids": [uploaded["id"]]}],
        },
        event_id=quiz_event.pk,
        questionnaire_id=questionnaire.pk,
    )
    submission_id = str(QuestionnaireSubmission.objects.get(user=build.user, questionnaire=questionnaire).pk)
    build.ids["submission"] = submission_id
    build.http(
        staff,
        "POST",
        "evaluate_submission",
        {"status": "approved", "score": "87.00", "comments": build.about_me("about-review-comment")},
        org_questionnaire_id=link.pk,
        submission_id=submission_id,
    )
    assert QuestionnaireEvaluation.objects.get(submission__pk=submission_id).evaluator_id == staff.pk


def community(build: Build) -> None:
    """Potluck, a poll vote, follows, a bookmark and a contact message."""
    shop, club = build.organizations["shop"], build.organizations["club"]
    main = build.events["main"]
    created = build.http(
        build.user,
        "POST",
        "create_potluck_item",
        {"name": build.mine("me-potluck-name"), "item_type": "food", "note": build.mine("me-potluck-note")},
        event_id=main.pk,
    )
    cook = build.other_person("cook")
    theirs = PotluckItem.objects.create(
        event=main,
        created_by=cook,
        name=build.mine("me-claimed-item-name"),
        item_type=PotluckItem.ItemTypes.FOOD,
        note=build.other("cook-potluck-note"),
    )
    build.markers.confirm_stored("cook-potluck-note", "events.PotluckItem", "note")
    build.http(build.user, "POST", "claim_potluck_item", None, event_id=main.pk, item_id=theirs.pk)
    build.ids.update({"potluck_created": created["id"], "potluck_claimed": str(theirs.pk)})

    OrganizationMember.objects.get_or_create(organization=club, user=build.user)
    poll_questionnaire = Questionnaire.objects.create(
        name="mk-poll", status=Questionnaire.QuestionnaireStatus.PUBLISHED
    )
    question = MultipleChoiceQuestion.objects.create(questionnaire=poll_questionnaire, question="mk-poll-question")
    answer = MultipleChoiceOption.objects.create(question=question, option="mk-poll-option")
    poll = Poll.objects.create(
        organization=club,
        questionnaire=poll_questionnaire,
        status=Poll.PollStatus.OPEN,
        opened_at=timezone.now(),
        vote_visibility=ResourceVisibility.MEMBERS_ONLY,
        result_visibility=ResourceVisibility.MEMBERS_ONLY,
    )
    build.http(
        build.user,
        "POST",
        "vote_poll",
        {"mc_answers": [{"question_id": str(question.pk), "option_ids": [str(answer.pk)]}]},
        poll_id=poll.pk,
    )
    build.http(build.user, "POST", "follow_organization", {}, slug=club.slug, expect=201)
    series = build.events["series_pass"].event_series
    build.http(build.user, "POST", "follow_event_series", {}, series_id=series.pk, expect=201)
    build.http(build.user, "POST", "bookmark_event", None, event_id=main.pk, expect=201)
    build.http(
        build.user,
        "POST",
        "contact_organization",
        {"subject": build.mine("me-contact-subject"), "message": build.mine("me-contact-message")},
        slug=shop.slug,
        expect=201,
    )
    build.ids.update({"poll": str(poll.pk), "series": str(series.pk)})


def make_series(build: Build) -> None:
    """The series and its online pass."""
    shop = build.organizations["shop"]
    series = EventSeries.objects.create(organization=shop, name="mk-series", slug="mk-series")
    series_pass, _events = make_series_pass(series, events=2)
    build.events["series_pass"] = series_pass


def own_organization(build: Build) -> None:
    """An organization of the person, a staff role, ownership transfers, an app and a name objection."""
    member = build.other_person("own-member")
    worker = build.other_person("own-staff")
    own = Organization.objects.create(
        name=build.mine("me-own-org"),
        slug="mk-me-own-org",
        owner=build.user,
        billing_name=build.mine("me-own-org-billing"),
    )
    build.organizations["own"] = own
    OrganizationMember.objects.create(organization=own, user=member)
    OrganizationStaff.objects.create(organization=own, user=worker)
    OrganizationStaff.objects.create(organization=build.organizations["club"], user=build.user)
    # The organizer notice of a day membership tier (#2072).
    DayMemberNoticeConfirmation.objects.create(
        organization=own,
        tier_name="mk-day-tier",
        user=build.user,
        user_email=build.user.email,
        version="1",
        confirmed_at=timezone.now(),
    )

    recipient = build.other("transfer-recipient-email", "mk-transfer-recipient-qz@example.com")
    with override_settings(FEATURE_ORGANIZATION_TRANSFER=True):
        given = build.http(
            build.user,
            "POST",
            "start_ownership_transfer",
            {
                "recipient_email": recipient,
                "recipient_email_confirm": recipient,
                "previous_owner_role": "stay_staff",
                "password": PASSWORD,
                "acknowledge": True,
            },
            slug=own.slug,
            expect=201,
        )
    build.markers.confirm_stored("transfer-recipient-email", "events.OrganizationOwnershipTransfer", "recipient_email")
    giver = build.other_person("giver")
    received = OrganizationOwnershipTransfer.objects.create(
        organization=build.organizations["quiet"],
        status=OwnershipTransferStatus.CANCELLED,
        from_user=giver,
        from_user_email=giver.email,
        to_user=build.user,
        recipient_email=build.user.email,
        previous_owner_role=OrganizationOwnershipTransfer.PreviousOwnerRole.LEAVE,
        admin_reason=build.other("transfer-admin-reason"),
        ended_at=timezone.now(),
    )
    build.markers.confirm_stored("transfer-admin-reason", "events.OrganizationOwnershipTransfer", "admin_reason")
    build.ids.update({"transfer_given": given["id"], "transfer_received": str(received.pk)})
    _oauth_app(build)
    build.http(build.user, "PUT", "set_attendee_name_sharing", {"shared": False})


def _oauth_app(build: Build) -> None:
    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        .decode()
    )
    provider = {
        **settings.OAUTH2_PROVIDER,
        "OIDC_ENABLED": True,
        "OIDC_RSA_PRIVATE_KEY": pem,
        "OIDC_ISS_ENDPOINT": "http://testserver",
        "OAUTH2_PROTECTED_RESOURCE_IDENTIFIER": "http://testserver",
        "OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS": ["http://testserver"],
    }
    # The provider is on when a key path is set; the key itself comes from ``provider``.
    switched_on = override_settings(
        OAUTH2_PROVIDER=provider,
        OAUTH_ISSUER="http://testserver",
        OIDC_SIGNING_KEY_PATH="test-key.pem",
        OIDC_SIGNING_KEY_ERRORS=[],
    )
    with switched_on:
        redirect = build.mine("me-app-redirect", "https://mk-me-app-qz.example.com/cb")
        app = build.http(
            build.user,
            "POST",
            "oauth_apps_create",
            {
                "name": build.mine("me-app-name"),
                "description": build.mine("me-app-description"),
                "client_type": "confidential",
                "redirect_uris": [redirect],
                "allowed_scopes": ["openid"],
            },
            expect=201,
        )
        build.upload("oauth_apps_logo", "logo", "logo.png", app_id=app["id"])
        stored = OAuthApplication.objects.get(pk=app["id"])
        build.ids.update({"oauth_app": str(stored.pk), "oauth_client_secret": app["client_secret"]})
        build.secret("secret-client-hash", stored.client_secret)
        build.markers.confirm_stored("secret-client-hash", "oauth.OAuthApplication", "client_secret")
        _consent(build, stored.client_id, redirect)
        grant = get_grant_model().objects.get(user=build.user)
        build.secret("secret-grant-code", grant.code)
        build.markers.confirm_stored("secret-grant-code", "oauth2_provider.Grant", "code")
        access = get_access_token_model().objects.create(
            user=build.user,
            application=stored,
            token="mk-secret-access-token-qz",
            scope="openid",
            expires=timezone.now() + timedelta(hours=1),
        )
        build.secret("secret-access-token", access.token)
        build.markers.confirm_stored("secret-access-token", "oauth2_provider.AccessToken", "token")


def _consent(build: Build, client_id: str, redirect: str) -> None:
    challenge = urlsafe_b64encode(hashlib.sha256(b"v" * 64).digest()).rstrip(b"=").decode()
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect,
            "scope": "openid",
            "state": "s",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    client = client_for(RevelUser.objects.get(pk=build.user.pk))
    url = f"{reverse('api:oauth_authorize_describe')}?{query}"
    described = client.get(url)
    assert described.status_code == 200, described.content
    decided = client.post(
        url,
        data={"allow": True, "consent_ticket": described.json()["consent_ticket"]},
        content_type="application/json",
    )
    assert decided.status_code == 200, decided.content


def records_of_staff(build: Build) -> None:
    """The rows that the export leaves out: bans, a private note, impersonation, actions as staff."""
    stern = build.organizations["stern"]
    warden = make_staff(build, stern, "manage_members")
    banned_email = build.other("ban-email", "mk-ban-other-qz@example.com")
    banned_handle = build.other("ban-telegram", "mkbanotherqz")
    build.http(
        warden,
        "POST",
        "create_blacklist_entry",
        {
            "email": banned_email,
            "telegram_username": banned_handle,
            "first_name": build.user.first_name,
            "last_name": build.user.last_name,
            "reason": build.hidden("ban-reason-resembling"),
        },
        slug=stern.slug,
        expect=201,
    )
    build.markers.confirm_stored("ban-email", "events.Blacklist", "email")
    build.markers.confirm_stored("ban-telegram", "events.Blacklist", "telegram_username")
    build.markers.confirm_stored("ban-reason-resembling", "events.Blacklist", "reason")
    request = build.http(
        build.user,
        "POST",
        "create_whitelist_request",
        {"message": build.mine("me-whitelist-message")},
        slug=stern.slug,
        expect=201,
    )
    build.ids["whitelist_request"] = request["id"]
    stored = WhitelistRequest.objects.get(pk=request["id"])
    assert stored.matched_blacklist_entries.count() == 1
    stored.decided_by = warden
    stored.save()
    club = build.organizations["club"]
    keeper = make_staff(build, club, "manage_members")
    build.http(
        keeper,
        "PUT",
        "upsert_user_note",
        {"body": build.hidden("private-staff-note")},
        slug=club.slug,
        user_id=build.user.pk,
    )
    build.markers.confirm_stored("private-staff-note", "events.OrganizationUserNote", "body")

    gate = build.organizations["gate"]
    Blacklist.objects.bulk_create(
        [Blacklist(organization=gate, user=build.user, reason=build.hidden("ban-reason-own"), created_by=gate.owner)]
    )
    build.markers.confirm_stored("ban-reason-own", "events.Blacklist", "reason")
    GlobalBan.objects.bulk_create(
        [
            GlobalBan(
                ban_type=GlobalBan.BanType.EMAIL,
                value="mk-global-ban@example.com",
                normalized_value="mk-global-ban@example.com",
                user=build.user,
                reason=build.hidden("global-ban-reason"),
                created_by=gate.owner,
            )
        ]
    )
    build.markers.confirm_stored("global-ban-reason", "accounts.GlobalBan", "reason")

    admin = build.other_person("admin")
    log = ImpersonationLog.objects.create(
        admin_user=admin,
        target_user=build.user,
        ip_address=build.other("admin-ip", "203.0.113.77"),
        user_agent=build.other("admin-browser"),
        token_jti=build.other("admin-jti"),
    )
    for name, field in (("admin-ip", "ip_address"), ("admin-browser", "user_agent"), ("admin-jti", "token_jti")):
        build.markers.confirm_stored(name, "accounts.ImpersonationLog", field)
    build.ids["impersonation"] = str(log.pk)

    # What the export leaves out on purpose.
    Notification.objects.create(
        user=build.user,
        notification_type="org_announcement",
        title=build.other("notification-title"),
        context={"note": "n"},
    )
    build.markers.confirm_stored("notification-title", "notifications.Notification", "title")
    attendee = build.other_person("checked-attendee")
    club_event = stages.event(club)
    theirs = Ticket.objects.create(
        event=club_event,
        tier=make_free_tier(club_event),
        user=attendee,
        guest_name=build.other("checked-guest-name"),
        status=Ticket.TicketStatus.CHECKED_IN,
        checked_in_by=build.user,
        checked_in_at=timezone.now(),
    )
    build.markers.confirm_stored("checked-guest-name", "events.Ticket", "guest_name")
    build.other("checked-ticket-id", str(theirs.pk))
    build.markers.confirm_stored("checked-ticket-id", "events.Ticket", "id")
    issued = OrganizationToken.objects.create(
        organization=club, issuer=build.user, name="mk-issued-token", grants_membership=False, grants_staff_status=True
    )
    build.secret("secret-issued-invite", issued.pk)
    build.markers.confirm_stored("secret-issued-invite", "events.OrganizationToken", "id")
    export = FileExport.objects.create(
        requested_by=build.user,
        export_type=FileExport.ExportType.ATTENDEE_LIST,
        parameters={"note": build.other("file-export-parameter")},
    )
    build.markers.confirm_stored("file-export-parameter", "common.FileExport", "parameters")
    build.ids["file_export"] = str(export.pk)

    EmailSuppression.objects.create(
        email=build.user.email,
        reason=EmailSuppression.Reason.HARD_BOUNCE,
        source=EmailSuppression.Source.ADMIN,
        detail=build.hidden("suppression-provider-detail"),
    )
    build.markers.confirm_stored("suppression-provider-detail", "notifications.EmailSuppression", "detail")
    EmailVerificationReminderTracking.objects.update_or_create(
        user=build.user, defaults={"last_reminder_sent_at": timezone.now() - timedelta(days=30)}
    )
