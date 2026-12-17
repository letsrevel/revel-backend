# src/telegram/controllers.py
"""Telegram API controllers."""

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from ninja_extra import route

from common.api_controller import api_controller
from common.authentication import I18nJWTAuth
from common.controllers import UserAwareController
from common.permissions import NotImpersonated, NotTenantSession
from common.schema import ErrorDetail, ResponseMessage
from common.throttling import UserDefaultThrottle, WriteThrottle
from telegram import service
from telegram.models import TelegramUser
from telegram.schema import BotNameSchema, TelegramLinkStatusSchema, TelegramOTPSchema


def _ensure_telegram_enabled() -> None:
    """Raise 404 when the Telegram integration is disabled on this instance."""
    if not settings.FEATURE_TELEGRAM:
        raise HttpError(404, str(_("Telegram integration is not enabled.")))


@api_controller("/telegram", tags=["Telegram"], auth=I18nJWTAuth(), throttle=UserDefaultThrottle())
class TelegramController(UserAwareController):
    """Controller for Telegram account linking."""

    @route.post(
        "/connect",
        response={200: ResponseMessage, 400: ErrorDetail, 403: ErrorDetail},
        throttle=WriteThrottle(),
        permissions=[NotImpersonated, NotTenantSession],
    )
    def connect_account(self, payload: TelegramOTPSchema) -> tuple[int, ResponseMessage]:
        """Link Telegram account using OTP from /connect command.

        Args:
            payload: OTP schema with 9-digit code.

        Returns:
            Success message if linking succeeds.

        Raises:
            HttpError: 400 if account already connected or OTP invalid/expired.

        Refused (403) in an impersonated session. Refused (403) in a session issued on a custom domain.
        """
        _ensure_telegram_enabled()
        claims = getattr(self.context.request, "jwt_claims", None) or {}  # type: ignore[union-attr]
        service.connect_accounts(self.user(), payload.cleaned_otp(), issued_at=claims.get("iat"))
        return 200, ResponseMessage(message="Telegram account linked successfully")

    @route.post(
        "/disconnect",
        response={200: None, 403: ErrorDetail},
        throttle=WriteThrottle(),
        permissions=[NotImpersonated],
    )
    def disconnect_account(self) -> None:
        """Disconnect Telegram account from Revel user.

        Raises:
            HttpError: 400 if no Telegram account is linked.

        Refused (403) in an impersonated session.
        """
        _ensure_telegram_enabled()
        service.disconnect_account(self.user())

    @route.get("/status", response=TelegramLinkStatusSchema)
    def get_link_status(self) -> TelegramLinkStatusSchema:
        """Check if user has linked Telegram account.

        Returns:
            Link status with connection state and username if connected.
        """
        _ensure_telegram_enabled()
        tg_user = TelegramUser.objects.filter(user=self.user()).first()
        return TelegramLinkStatusSchema(
            connected=tg_user is not None, telegram_username=tg_user.telegram_username if tg_user else None
        )

    @route.get("/botname", response=BotNameSchema)
    def get_bot_name(self) -> BotNameSchema:
        """Get the Telegram bot name.

        Returns:
            Bot name retrieved from Telegram API (cached for 24 hours).
        """
        _ensure_telegram_enabled()
        bot_name = service.get_bot_name()
        return BotNameSchema(botname=bot_name)
