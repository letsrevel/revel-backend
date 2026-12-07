"""Transactional account email-send task (verification, activation, password reset, email change, deletion).

A single template-driven Celery task — :func:`send_account_email` — renders and sends every
transactional account email. Each message type is described by an :data:`_CONFIGS` entry
(template base, frontend link path, and any required extra context), so adding a new message is a
one-line config addition rather than another near-identical wrapper task.

Every body is rendered with ``frontend_base_url`` in context and every link-bearing template uses
the same ``action_link`` key, so the config carries only what actually differs per message —
no per-template "does this one use the base URL / a link" flags.

Consolidated from eight per-message wrapper tasks (issue #608). The old task names
(``accounts.tasks.send_verification_email`` etc.) are **gone** — deploys must drain Celery
(``safe_reboot``) so no in-flight message references a removed name.
"""

import dataclasses
import enum
from urllib.parse import quote

import structlog
from celery import shared_task
from django.template.loader import render_to_string
from django.utils import translation

from accounts.utils.language import is_supported_language, recipient_language
from common.models import SiteSettings
from common.tasks import send_email
from common.utils import render_plain_text

logger = structlog.get_logger(__name__)


class AccountEmail(enum.StrEnum):
    """The transactional account email types dispatched via :func:`send_account_email`."""

    VERIFICATION = "verification"
    ACTIVATION = "activation"
    PASSWORD_RESET = "password_reset"
    CHANGE_CONFIRMATION = "change_confirmation"
    CHANGE_NOTICE = "change_notice"
    CHANGE_COMPLETED_OLD = "change_completed_old"
    CHANGE_COMPLETED_NEW = "change_completed_new"
    TOTP_LOCKED = "totp_locked"
    DELETION = "deletion"
    REFERRAL_APPLICATION_RECEIVED = "referral_application_received"
    REFERRAL_INVITE = "referral_invite"
    REFERRAL_ENROLLED = "referral_enrolled"
    REFERRAL_REJECTED = "referral_rejected"


@dataclasses.dataclass(frozen=True)
class _Config:
    """Static description of one transactional account email.

    Attributes:
        template_base: Stem under ``accounts/emails/`` — renders ``{base}_subject.txt``,
            ``{base}_body.txt`` and ``{base}_body.html``. The body templates receive
            ``frontend_base_url`` and, for link-bearing messages, ``action_link``.
        link_path: Frontend path (a ``{token}`` format string) appended to ``frontend_base_url``
            to build ``action_link``. ``None`` for the informational emails that carry no link.
        required_context_keys: Caller-supplied context keys the templates require — validated
            up front so a bad dispatch fails fast instead of rendering a partial email.
        link_optional: The message renders without its link when no token is given (a message queued
            by an older web process, before the link existed).
    """

    template_base: str
    link_path: str | None = None
    required_context_keys: tuple[str, ...] = ()
    link_optional: bool = False


_CONFIGS: dict[AccountEmail, _Config] = {
    AccountEmail.VERIFICATION: _Config(
        template_base="email_verification",
        link_path="/login/confirm-email?token={token}",
    ),
    AccountEmail.ACTIVATION: _Config(
        template_base="account_activation",
        link_path="/login/reset-password?token={token}",
    ),
    AccountEmail.PASSWORD_RESET: _Config(
        template_base="password_reset",
        link_path="/login/reset-password?token={token}",
    ),
    AccountEmail.CHANGE_CONFIRMATION: _Config(
        template_base="email_change_confirmation",
        link_path="/account/confirm-email-change?token={token}",
    ),
    AccountEmail.CHANGE_NOTICE: _Config(
        template_base="email_change_notice",
        required_context_keys=("masked_new_email",),
    ),
    AccountEmail.CHANGE_COMPLETED_OLD: _Config(
        template_base="email_change_completed_old",
        link_path="/account/email-change-revert?token={token}",
        link_optional=True,
        required_context_keys=("old_email", "new_email"),
    ),
    AccountEmail.CHANGE_COMPLETED_NEW: _Config(
        template_base="email_change_completed_new",
        required_context_keys=("old_email", "new_email"),
    ),
    AccountEmail.TOTP_LOCKED: _Config(template_base="totp_locked"),
    AccountEmail.DELETION: _Config(
        template_base="account_delete",
        link_path="/account/confirm-deletion?token={token}",
    ),
    AccountEmail.REFERRAL_APPLICATION_RECEIVED: _Config(
        template_base="referral_application_received",
        required_context_keys=("code",),
    ),
    AccountEmail.REFERRAL_INVITE: _Config(
        template_base="referral_invite",
        link_path="/register?referral_invite={token}",
        required_context_keys=("code", "revenue_share_percent", "admin_note"),
    ),
    AccountEmail.REFERRAL_ENROLLED: _Config(
        template_base="referral_enrolled",
        required_context_keys=("code", "revenue_share_percent"),
    ),
    AccountEmail.REFERRAL_REJECTED: _Config(
        template_base="referral_rejected",
        required_context_keys=("admin_note",),
    ),
}


# ignore_result: with CELERY_RESULT_EXTENDED the result row would store the one-time token (#1733).
@shared_task(name="accounts.tasks.send_account_email", ignore_result=True)
def send_account_email(
    email_type: str,
    to: str,
    *,
    token: str | None = None,
    context: dict[str, str] | None = None,
) -> None:
    """Render and send a transactional account email.

    Args:
        email_type: An :class:`AccountEmail` value selecting the message and its template set.
        to: Recipient email address.
        token: Single-use token for the link-bearing emails (verification, activation,
            password reset, email-change confirmation, deletion). ``None`` for the
            informational email-change emails.
        context: Extra template context required by some message types — e.g.
            ``{"masked_new_email": ...}`` for the change notice, or
            ``{"old_email": ..., "new_email": ...}`` for the change-completed emails.
            Two optional keys steer the action link of link-bearing messages; message types
            without a link ignore both:

            - ``"return_url"`` (a relative path, used only by the verification email) is appended
              as a fully percent-encoded ``returnUrl`` query param.
            - ``"deletion_token"`` (verification email only) adds the "didn't sign up? delete your
              account" link; it gets the same ``return_host`` hint as the action link. Absent from
              messages queued by an older web process, which then render without that line.
            - ``"return_host"`` (white-label, #1156) is the hostname of the tenant (custom) domain
              the request came from, appended as a percent-encoded ``return_host`` query param so
              the platform page can send the user back after the action. SECURITY: the link itself
              is *always* built on the platform base URL, never on this host; the hint carries no
              credential.

            An optional ``"language"`` key (a code from ``settings.LANGUAGES``) sets the language the
            email is rendered in; without a valid one it is looked up from the account matching ``to``,
            then ``settings.LANGUAGE_CODE``. Old workers ignore it.

            Rolling deploy, both directions: a message queued before #1156 has no ``return_host``
            key and renders a plain link. A hinted message delivered to a worker that predates
            #1156 is accepted (unknown context keys are ignored, and the task has no ``return_host``
            kwarg to break on), so the email is sent without the hint.

    Raises:
        ValueError: If a link-bearing email type is dispatched without a token, or a message
            type is dispatched without its required context keys.
    """
    config = _CONFIGS[AccountEmail(email_type)]
    logger.info("account_email_sending", email_type=email_type)

    caller_context = context or {}
    missing_keys = [key for key in config.required_context_keys if key not in caller_context]
    if missing_keys:
        raise ValueError(f"{email_type} email requires context keys: {', '.join(missing_keys)}")

    site_settings = SiteSettings.get_solo()
    body_context: dict[str, str] = {"frontend_base_url": site_settings.frontend_base_url, **caller_context}
    if config.link_path is not None and not (token is None and config.link_optional):
        if token is None:
            raise ValueError(f"{email_type} email requires a token")
        action_link = site_settings.frontend_base_url + config.link_path.format(token=token)
        if email_type == AccountEmail.VERIFICATION and (return_url := caller_context.get("return_url")) is not None:
            # safe="" so "&", "=", "?" and "/" are encoded and can't inject extra query params.
            action_link += "&returnUrl=" + quote(return_url, safe="")
        if return_host := caller_context.get("return_host"):
            action_link += ("&" if "?" in action_link else "?") + "return_host=" + quote(return_host, safe="")
        body_context["action_link"] = action_link
        if email_type == AccountEmail.VERIFICATION and (deletion_token := caller_context.get("deletion_token")):
            deletion_link = site_settings.frontend_base_url + f"/account/confirm-deletion?token={deletion_token}"
            if return_host:
                deletion_link += "&return_host=" + quote(return_host, safe="")
            body_context["deletion_link"] = deletion_link

    # Workers have no active language: render in the recipient's. The caller passes it in ``context``
    # because a lookup by ``to`` misses when the address is not (yet) the user's, e.g. an email change.
    language = caller_context.get("language")
    if language is None or not is_supported_language(language):
        language = recipient_language(to)
    with translation.override(language):
        subject = str(render_plain_text(f"accounts/emails/{config.template_base}_subject.txt")).strip()
        body = render_plain_text(f"accounts/emails/{config.template_base}_body.txt", body_context)
        html_body = render_to_string(f"accounts/emails/{config.template_base}_body.html", body_context)
    send_email(to=to, subject=subject, body=body, html_body=html_body)

    logger.info("account_email_sent", email_type=email_type)
