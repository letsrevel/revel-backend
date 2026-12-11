"""The organization FAQ PUT (#1801) is app-token reachable, so it never returns the financial identity (R-101)."""

import pytest
from django.test.client import Client

from events.models import Organization
from oauth.models import OAuthApplication
from oauth.tests.test_auth_class import make_access_token

pytestmark = pytest.mark.django_db

# contact_email is public on purpose (shown only in EMAIL contact mode), so it is not listed here.
ADMIN_ONLY = (
    "vat_id",
    "tax_registration_number",
    "billing_name",
    "billing_email",
    "stripe_account_id",
    "stripe_account_email",
    "membership_payment_instructions",
    "invoicing_mode",
)


def test_app_token_faq_put_returns_no_financial_identity(
    organization: Organization, oauth_app: OAuthApplication
) -> None:
    Organization.objects.filter(pk=organization.pk).update(vat_id="ATU12345678", billing_name="Secret GmbH")
    token = make_access_token(organization.owner, oauth_app, "org:read org:settings")
    response = Client(HTTP_AUTHORIZATION=f"Bearer {token}").put(
        f"/api/organization-admin/{organization.slug}/faq",
        data={"entries": [{"question": "Parking?", "answer": "Yes."}]},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["faq"] == [{"question": "Parking?", "answer": "Yes."}]
    assert not set(ADMIN_ONLY) & set(body)
    assert "ATU12345678" not in response.content.decode()
    assert "Secret GmbH" not in response.content.decode()
    assert response.headers["ETag"]
