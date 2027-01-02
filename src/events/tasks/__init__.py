"""Celery tasks for event management.

This package groups the event app's asynchronous tasks by domain
(attendees, payments, invoicing, recurrence, subscriptions, waitlist,
exports, organization). Every task is re-exported here so the historical
``from events.tasks import <task>`` import path keeps working.
"""

from events.tasks.announcements import resend_announcements_to_new_signups, send_scheduled_announcements
from events.tasks.attendees import (
    build_attendee_visibility_flags,
    reconcile_attendee_counts,
    send_guest_rsvp_confirmation,
    send_guest_ticket_confirmation,
)
from events.tasks.ban_rsvps import end_yes_rsvps_of_banned_task
from events.tasks.blacklist import link_blacklist_entries_for_user_task, recover_blacklist_links
from events.tasks.custom_domains import (
    delete_organization_cloudflare_hostnames,
    notify_custom_domain_problem,
    notify_turnstile_sync_problem,
    reconcile_turnstile_hostnames,
    sync_custom_domains_task,
)
from events.tasks.day_member_cancellation import (
    cancel_day_members_of_event,
    send_day_member_cancelled_email,
)
from events.tasks.day_members import (
    erase_unconfirmed_day_members,
    send_day_member_email,
)
from events.tasks.exports import (
    generate_attendee_export_task,
    generate_member_register_export_task,
    generate_questionnaire_export_task,
)
from events.tasks.guest_questionnaires import send_guest_questionnaire_confirmation
from events.tasks.invoicing import (
    calculate_referral_payouts,
    deliver_attendee_credit_note_task,
    deliver_attendee_invoice_task,
    generate_attendee_credit_note_task,
    generate_attendee_invoice_task,
    generate_monthly_invoices_task,
    notify_skipped_fiscal_documents_task,
    redispatch_undelivered_invoices_task,
    revalidate_single_vat_id_task,
    revalidate_vat_ids_task,
    send_invoice_email_task,
)
from events.tasks.kept_holdings import remove_due_kept_holdings
from events.tasks.member_register import auto_link_member_records, send_member_register_invite
from events.tasks.organization import (
    reset_demo_data,
    send_organization_contact_email_verification,
    send_org_nudges,
    send_organization_contact_message_email,
)
from events.tasks.ownership_transfer import complete_due_ownership_transfers, send_ownership_transfer_notice
from events.tasks.payments import cleanup_expired_payments, cleanup_ticket_file_cache
from events.tasks.recurrence import generate_recurring_events_task, generate_single_series_events_task
from events.tasks.refunds import (
    refund_cancelled_event_tickets,
    refund_one_cancelled_event_ticket,
    send_event_refund_summary_task,
)
from events.tasks.reservations import (
    expire_checkouts_of_banned_buyers,
    release_unpaid_reservation,
    release_unpaid_reservations,
)
from events.tasks.revenue import generate_revenue_report_task, send_scheduled_revenue_reports_task
from events.tasks.sale_records import delete_expired_sale_records
from events.tasks.seating import cleanup_expired_seat_holds
from events.tasks.series_pass import materialize_series_pass_holders, reconcile_series_pass_tickets
from events.tasks.stripe_webhooks import prune_stripe_webhook_events
from events.tasks.subscriptions import (
    cancel_unlinked_stripe_subscriptions,
    expire_subscriptions_past_grace,
    migrate_plan_subscribers,
    reconcile_stripe_subscriptions,
    resync_org_subscription_fees,
    send_subscription_renewal_reminders,
)
from events.tasks.waitlist import (
    expire_waitlist_offers_task,
    nudge_open_waitlists_task,
    process_waitlist_for_event_task,
    send_waitlist_offer_notification_task,
)

__all__ = [
    "end_yes_rsvps_of_banned_task",
    "erase_unconfirmed_day_members",
    "delete_expired_sale_records",
    "remove_due_kept_holdings",
    "send_day_member_email",
    "cancel_day_members_of_event",
    "send_day_member_cancelled_email",
    "link_blacklist_entries_for_user_task",
    "recover_blacklist_links",
    "auto_link_member_records",
    "send_member_register_invite",
    "build_attendee_visibility_flags",
    "reconcile_attendee_counts",
    "calculate_referral_payouts",
    "cleanup_expired_payments",
    "cleanup_expired_seat_holds",
    "cleanup_ticket_file_cache",
    "deliver_attendee_credit_note_task",
    "deliver_attendee_invoice_task",
    "expire_subscriptions_past_grace",
    "expire_waitlist_offers_task",
    "generate_attendee_credit_note_task",
    "generate_attendee_export_task",
    "generate_member_register_export_task",
    "generate_attendee_invoice_task",
    "generate_monthly_invoices_task",
    "generate_questionnaire_export_task",
    "generate_recurring_events_task",
    "generate_revenue_report_task",
    "generate_single_series_events_task",
    "materialize_series_pass_holders",
    "reconcile_series_pass_tickets",
    "migrate_plan_subscribers",
    "notify_skipped_fiscal_documents_task",
    "nudge_open_waitlists_task",
    "process_waitlist_for_event_task",
    "prune_stripe_webhook_events",
    "reconcile_stripe_subscriptions",
    "redispatch_undelivered_invoices_task",
    "refund_cancelled_event_tickets",
    "refund_one_cancelled_event_ticket",
    "expire_checkouts_of_banned_buyers",
    "release_unpaid_reservation",
    "release_unpaid_reservations",
    "resend_announcements_to_new_signups",
    "reset_demo_data",
    "resync_org_subscription_fees",
    "revalidate_single_vat_id_task",
    "revalidate_vat_ids_task",
    "delete_organization_cloudflare_hostnames",
    "notify_custom_domain_problem",
    "notify_turnstile_sync_problem",
    "reconcile_turnstile_hostnames",
    "sync_custom_domains_task",
    "send_event_refund_summary_task",
    "send_guest_questionnaire_confirmation",
    "send_guest_rsvp_confirmation",
    "send_guest_ticket_confirmation",
    "send_invoice_email_task",
    "send_organization_contact_email_verification",
    "send_org_nudges",
    "send_organization_contact_message_email",
    "send_scheduled_announcements",
    "send_scheduled_revenue_reports_task",
    "send_subscription_renewal_reminders",
    "send_ownership_transfer_notice",
    "complete_due_ownership_transfers",
    "send_waitlist_offer_notification_task",
    "cancel_unlinked_stripe_subscriptions",
]
