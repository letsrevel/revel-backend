"""The money side of the full-life person: referrals, payments, invoices, memberships and the register."""

import typing as t
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from accounts.models import (
    Referral,
    ReferralApplication,
    ReferralCode,
    ReferralPayout,
    ReferralPayoutStatement,
)
from api.tests.test_personal_data import stages
from api.tests.test_personal_data.full_life import Build
from api.tests.test_personal_data.full_life_events import make_staff
from common.models import SiteSettings
from events.models import (
    AttendeeInvoice,
    AttendeeInvoiceCreditNote,
    CustomerProfile,
    HeldSeriesPass,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationToken,
    Payment,
    SkippedFiscalDocument,
    Ticket,
)
from events.tests.payment_step_helpers import make_tier, pay


def referral(build: Build) -> None:
    """An application, then the person's own code, a referred person, a payout and its statement."""
    SiteSettings.objects.update_or_create(
        pk=SiteSettings.get_solo().pk, defaults={"referral_applications_enabled": True}
    )
    build.http(
        build.user,
        "POST",
        "referral-apply",
        {"email": build.user.email, "code": "MKMEAPPLY", "note": build.mine("me-referral-note")},
        expect=202,
    )
    admin = build.other_person("decider")
    application = ReferralApplication.objects.get(email=build.user.email)
    application.admin_note = build.about_me("about-referral-note")
    application.user = build.user
    application.decided_by = admin
    application.save()
    code = ReferralCode.objects.create(user=build.user, code=build.mine("me-referral-code", "MKMEOWNCODE"))
    referred = build.other_person("referred")
    made = Referral.objects.create(
        referral_code=code, referrer=build.user, referred_user=referred, revenue_share_percent=Decimal("12.50")
    )
    today = timezone.now().date()
    payout = ReferralPayout.objects.create(
        referral=made,
        status="paid",
        period_start=today - timedelta(days=60),
        period_end=today - timedelta(days=31),
        net_platform_fees=Decimal("200.00"),
        payout_amount=Decimal("25.00"),
        currency="EUR",
        stripe_transfer_id=build.mine("me-transfer-id"),
    )
    statement = ReferralPayoutStatement.objects.create(
        payout=payout,
        document_type=ReferralPayoutStatement.DocumentType.choices[0][0],
        document_number=build.mine("me-statement-number"),
        amount_gross=Decimal("25.00"),
        amount_net=Decimal("25.00"),
        amount_vat=Decimal("0.00"),
        vat_rate=Decimal("0.00"),
        currency="EUR",
        referrer_name=build.mine("me-statement-name"),
        platform_business_name="Platform",
        platform_business_address="Platform Street 1",
        platform_vat_id="ATU00000000",
    )
    build.ids.update({"payout": str(payout.pk), "statement": str(statement.pk), "application": str(application.pk)})


def _buy_online(build: Build, key: str, organization: Organization, billing: bool) -> Ticket:
    """One online ticket of 10 EUR for the person only, paid."""
    event = stages.event(organization)
    tier = make_tier(event)
    body: dict[str, t.Any] = {
        "items": [{"tier_id": str(tier.pk), "tickets": [{"guest_name": build.user.first_name}]}],
    }
    if billing:
        body["billing_info"] = {
            "billing_name": build.mine("me-invoice-name"),
            "billing_address": build.mine("me-invoice-address"),
            "billing_email": build.mine("me-invoice-email", "mk-me-invoice-qz@example.com"),
            "vat_country_code": "AT",
        }
    reservation = build.http(build.user, "POST", "multi_tier_checkout", body, event_id=event.pk)
    build.http(build.user, "POST", "checkout_session", reservation_id=reservation["reservation_id"])
    session_id = Payment.objects.get(ticket__event=event).stripe_session_id
    assert session_id is not None
    details = {"customer_details": {"name": build.mine(f"me-stripe-payload-{key}")}}
    assert pay(session_id, 1000, session_fields=details).status_code == 200
    ticket = Ticket.objects.get(user=build.user, event=event)
    assert ticket.status == Ticket.TicketStatus.ACTIVE, ticket.status
    build.ids.update(
        {
            f"{key}_event": str(event.pk),
            f"{key}_ticket": str(ticket.pk),
            f"{key}_payment": str(ticket.payment.pk),
            f"{key}_session": session_id,
        }
    )
    return ticket


def payments(build: Build) -> None:
    """An invoiced purchase, a refunded purchase, a series pass, and other fiscal documents."""
    shop = build.organizations["shop"]
    invoiced = _buy_online(build, "invoiced", shop, billing=True)
    invoice = AttendeeInvoice.objects.get(user=build.user)
    assert invoice.status == AttendeeInvoice.InvoiceStatus.ISSUED, invoice.status
    build.ids.update({"invoice": str(invoice.pk), "invoice_number": invoice.invoice_number})

    refunded = _buy_online(build, "refunded", shop, billing=False)
    build.http(
        shop.owner,
        "POST",
        "refund_ticket_payment",
        {"reason": "moved"},
        event_id=refunded.event_id,
        ticket_id=refunded.pk,
    )

    series_pass = build.events["series_pass"]
    reservation = build.http(build.user, "POST", "checkout_series_pass", None, pass_id=series_pass.pk)
    build.http(build.user, "POST", "series_pass_checkout_session", None, reservation_id=reservation["reservation_id"])
    session_id = (
        Payment.objects.filter(user=build.user, ticket__held_pass__series_pass=series_pass)
        .values_list("stripe_session_id", flat=True)
        .first()
    )
    assert session_id is not None
    assert pay(session_id, 2000).status_code == 200
    held = build.user.held_series_passes.get()
    assert held.status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE, held.status
    build.ids.update({"held_pass": str(held.pk), "series_pass": str(series_pass.pk)})

    note = AttendeeInvoiceCreditNote.objects.create(
        invoice=invoice,
        credit_note_number=build.mine("me-credit-note-number"),
        amount_gross=Decimal("10.00"),
        amount_net=Decimal("8.20"),
        amount_vat=Decimal("1.80"),
        line_items=invoice.line_items,
        issued_at=timezone.now(),
    )
    skipped = SkippedFiscalDocument.objects.create(
        kind=SkippedFiscalDocument.Kind.INVOICE,
        reason_code=SkippedFiscalDocument.ReasonCode.choices[0][0],
        policy_country="AT",
        reason="mk-skipped-reason",
        organization=shop,
        event=invoiced.event,
        user=build.user,
        stripe_session_id="cs_mk_skipped",
        buyer_name=build.mine("me-skipped-buyer"),
        currency="EUR",
        total_gross=Decimal("7.00"),
        total_net=Decimal("5.74"),
        total_vat=Decimal("1.26"),
        line_items=[{**invoice.line_items[0], "description": build.other("skipped-line-description")}],
        resolved_by=shop.owner,
        resolved_at=timezone.now(),
    )
    build.markers.confirm_stored("skipped-line-description", "events.SkippedFiscalDocument", "line_items")
    build.ids.update({"credit_note": str(note.pk), "skipped_document": str(skipped.pk)})


def memberships(build: Build) -> None:
    """A membership request, a personal invitation, two subscriptions and a register entry."""
    club, shop = build.organizations["club"], build.organizations["shop"]
    Organization.objects.filter(pk=club.pk).update(accept_membership_requests=True)
    keeper = make_staff(build, club, "manage_members", "manage_subscriptions")
    gold = MembershipTier.objects.create(organization=club, name="mk-tier-gold")
    build.ids["tier"] = str(gold.pk)
    request = build.http(
        build.user,
        "POST",
        "create_membership_request",
        {"message": build.mine("me-membership-message")},
        slug=club.slug,
    )
    build.http(
        keeper,
        "POST",
        "approve_membership_request",
        {"tier_id": str(gold.pk)},
        slug=club.slug,
        request_id=request["id"],
        expect=204,
    )
    build.ids["membership_request"] = request["id"]

    inviter = make_staff(build, shop, "manage_members", "manage_subscriptions")
    silver = MembershipTier.objects.create(organization=shop, name="mk-tier-silver")
    token = OrganizationToken.objects.create(
        organization=shop,
        issuer=inviter,
        invitee=build.user,
        membership_tier=silver,
        grants_membership=True,
        max_uses=1,
        expires_at=timezone.now() + timedelta(days=30),
    )
    build.secret("secret-claimed-invite", token.pk)
    build.markers.confirm_stored("secret-claimed-invite", "events.OrganizationToken", "id")
    build.http(build.user, "POST", "organization_claim_invitation", None, token=token.pk)

    yearly = MembershipSubscriptionPlan.objects.create(
        tier=gold,
        name="mk-plan-yearly",
        price=Decimal("40.00"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.YEAR,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )
    subscription = build.http(
        keeper,
        "POST",
        "create_subscription",
        {"plan_id": str(yearly.pk), "user_id": str(build.user.pk)},
        slug=club.slug,
        expect=201,
    )
    payment = build.http(
        keeper,
        "POST",
        "record_subscription_payment",
        {"amount": "40.00", "currency": "EUR", "notes": build.about_me("about-payment-note")},
        slug=club.slug,
        sub_id=subscription["id"],
        expect=201,
    )
    build.ids.update({"subscription": subscription["id"], "subscription_payment": payment["id"]})
    _online_subscription(build, shop, silver)
    _register_entry(build)


def _online_subscription(build: Build, shop: Organization, tier: MembershipTier) -> None:
    monthly = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="mk-plan-monthly",
        price=Decimal("5.00"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
    )
    CustomerProfile.objects.create(
        user=build.user, organization=shop, stripe_customer_id=build.mine("me-stripe-customer", "cus_mkmeqz")
    )
    subscription = MembershipSubscription.objects.create(
        user=build.user,
        plan=monthly,
        organization=shop,
        status=MembershipSubscription.SubscriptionStatus.PENDING,
        stripe_subscription_id=build.mine("me-stripe-subscription", "sub_mkmeqz"),
    )
    stages.pay_subscription_invoice("mkmeqz", amount=500, fee=0)
    subscription.refresh_from_db()
    assert subscription.payments.get().amount == Decimal("5.00")
    build.ids["online_subscription"] = str(subscription.pk)


def _register_entry(build: Build) -> None:
    annals = build.organizations["annals"]
    clerk = make_staff(build, annals, "manage_members")
    tier = MembershipTier.objects.create(organization=annals, name="mk-tier-annals")
    created = build.http(
        clerk,
        "POST",
        "create_member_register_record",
        {
            "full_name": build.mine("me-register-name"),
            "email": build.user.email,
            "tier_id": str(tier.pk),
            "valid_from": "2024-03-01T00:00:00Z",
        },
        slug=annals.slug,
        expect=201,
    )
    build.http(clerk, "POST", "invite_member_register_record", None, slug=annals.slug, record_id=created["id"])
    record = MembershipRecord.objects.get(pk=created["id"])
    assert record.invite_token
    token = record.invite_token
    build.secret("secret-register-invite", token)
    build.markers.confirm_stored("secret-register-invite", "events.MembershipRecord", "invite_token")
    build.http(build.user, "POST", "claim_member_register_invite", None, token=token)
    record.refresh_from_db()
    assert record.user_id == build.user.pk
    build.ids["register_entry"] = str(record.pk)
