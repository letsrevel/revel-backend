"""This module contains the controllers for the authentication app."""

import pyotp
import structlog
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from ninja_extra import route

from accounts import schema
from accounts.models import RevelUser
from accounts.service import totp_settings as totp_settings_service
from common.api_controller import api_controller
from common.authentication import I18nJWTAuth
from common.controllers.base import UserAwareController
from common.permissions import NotImpersonated
from common.schema import ErrorDetail
from common.throttling import OTPThrottle

logger = structlog.get_logger(__name__)


# A *user* throttle: an anonymous-only throttle skips authenticated requests, which would leave
# TOTP verification unlimited.
@api_controller("/otp", tags=["OTP"], auth=I18nJWTAuth(), throttle=OTPThrottle())
class OtpController(UserAwareController):
    @route.get(
        "/setup",
        response={200: schema.TOTPProvisioningUriSchema, 400: ErrorDetail, 403: ErrorDetail},
        url_name="setup-otp",
        permissions=[NotImpersonated],
    )
    def setup_otp(
        self,
    ) -> schema.TOTPProvisioningUriSchema:
        """Get the TOTP provisioning URI to configure an authenticator app.

        Returns a URI (often as QR code) to scan with authenticator apps like Google Authenticator
        or Authy. Each call issues a new secret, so only the most recent QR code works. Returns 400 if
        2FA is already enabled. After scanning, verify the setup with
        POST /otp/verify to activate 2FA. Refused (403) in an impersonated session.
        """
        user = self.user()
        if user.totp_active:
            raise HttpError(400, str(_("OTP is already enabled.")))
        totp_settings_service.rotate_totp_secret(user)
        provisioning_uri = pyotp.totp.TOTP(user.totp_secret).provisioning_uri(
            name=user.email,
            issuer_name=settings.TOTP_ISSUER_NAME,
        )
        return schema.TOTPProvisioningUriSchema(uri=provisioning_uri)

    @route.post(
        "/verify",
        response={
            200: schema.RevelUserSchema,
            400: ErrorDetail,
            403: ErrorDetail,
            429: schema.LoginRateLimitSchema,
        },
        url_name="enable-otp",
        permissions=[NotImpersonated],
    )
    def enable_otp(self, payload: schema.OTPConfirmSchema) -> RevelUser:
        """Activate 2FA by verifying the current password and the TOTP code from the authenticator app.

        Call this after GET /otp/setup with the account password and a code from your authenticator
        app. On success, activates 2FA for the account. Future logins will require the TOTP code via
        POST /auth/token/pair/otp. Returns 400 if the account has no usable password (set one first) or
        the password is wrong, 403 if the code is invalid, and 429 with a `Retry-After` header after too
        many wrong codes (code `totp_locked`) or wrong passwords (code `password_locked`).
        Refused (403) in an impersonated session.
        """
        return totp_settings_service.enable_totp(self.user(), payload.otp, payload.password)

    @route.post(
        "/disable",
        response={
            200: schema.RevelUserSchema,
            400: ErrorDetail,
            403: ErrorDetail,
            429: schema.LoginRateLimitSchema,
        },
        url_name="disable-otp",
        permissions=[NotImpersonated],
    )
    def disable_otp(self, payload: schema.OTPConfirmSchema) -> RevelUser:
        """Deactivate 2FA after verifying the current TOTP code and the account password.

        The TOTP code is checked first, so a wrong password is only reported once the code is right.
        After disabling, login will only require email and password via POST /auth/token/pair.
        Returns 403 if the TOTP code is invalid, 400 if the account has no usable password or the
        password is wrong, and 429 with a `Retry-After` header after too many wrong codes (code
        `totp_locked`) or wrong passwords (code `password_locked`).
        Refused (403) in an impersonated session.
        """
        return totp_settings_service.disable_totp(self.user(), payload.otp, payload.password)
