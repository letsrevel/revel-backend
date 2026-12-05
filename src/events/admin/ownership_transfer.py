"""Admin for organization ownership transfers (#1668): the read-only audit list and the admin transfer view."""

import typing as t

from django import forms
from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin
from unfold.widgets import UnfoldAdminTextareaWidget, UnfoldAdminTextInputWidget, UnfoldBooleanWidget

from accounts.models import RevelUser
from events import models
from events.admin.subscription import NoOwnDeleteMixin
from events.service.organization_service.ownership_transfer import OwnershipTransferError, transfer_ownership_now

TRANSFER_TEMPLATE = "admin/events/ownership_transfer_form.html"


class TransferOwnershipForm(forms.Form):
    """Superuser form to move an organization to an existing account at once."""

    recipient = forms.CharField(
        label=_("New owner (username)"),
        widget=UnfoldAdminTextInputWidget(),
        help_text=_("The username of an existing account (case does not matter)."),
    )
    previous_owner_role = forms.ChoiceField(
        label=_("The previous owner"),
        choices=models.OrganizationOwnershipTransfer.PreviousOwnerRole.choices,
        initial=models.OrganizationOwnershipTransfer.PreviousOwnerRole.STAY_STAFF,
        widget=forms.RadioSelect,
    )
    disconnect_integrations = forms.BooleanField(
        required=False,
        widget=UnfoldBooleanWidget(),
        help_text=_("Disconnect the external platforms. This always happens when the previous owner leaves."),
    )
    reason = forms.CharField(
        widget=UnfoldAdminTextareaWidget(),
        help_text=_("For the audit record. It is never sent in an email."),
    )

    def clean_recipient(self) -> RevelUser:
        """Resolve the username to one existing account. Case-only twins need the exact case."""
        username = self.cleaned_data["recipient"].strip()
        matches = list(RevelUser.objects.filter(username__iexact=username)[:2])
        if not matches:
            raise forms.ValidationError(str(_("No account has this username.")))
        if len(matches) == 1:
            return matches[0]
        exact = [match for match in matches if match.username == username]
        if len(exact) != 1:
            raise forms.ValidationError(
                str(_("More than one account matches this username. Enter it with the exact case."))
            )
        return exact[0]


def transfer_ownership_view(
    model_admin: ModelAdmin,
    request: HttpRequest,
    object_id: t.Any,
) -> HttpResponse:
    """Show the transfer form (GET) and run the transfer (POST) for one organization. Superusers only."""
    change_url = reverse("admin:events_organization_change", args=[object_id])
    organization = models.Organization.objects.select_related("owner").filter(pk=object_id).first()
    if not request.user.is_superuser or organization is None:
        return HttpResponseRedirect(change_url)

    form = TransferOwnershipForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            transfer_ownership_now(
                admin=request.user,
                organization=organization,
                recipient=form.cleaned_data["recipient"],
                previous_owner_role=form.cleaned_data["previous_owner_role"],
                disconnect_integrations=form.cleaned_data["disconnect_integrations"],
                reason=form.cleaned_data["reason"],
            )
        except OwnershipTransferError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, str(_("Ownership of the organization was transferred.")))
            return HttpResponseRedirect(change_url)

    context = {
        **model_admin.admin_site.each_context(request),
        "title": _("Transfer ownership"),
        "organization": organization,
        "form": form,
        "opts": model_admin.model._meta,
        "change_url": change_url,
    }
    return TemplateResponse(request, TRANSFER_TEMPLATE, context)


@admin.register(models.OrganizationOwnershipTransfer)
class OrganizationOwnershipTransferAdmin(NoOwnDeleteMixin, ModelAdmin):  # type: ignore[misc]
    """Read-only audit list of ownership transfers. Token hashes are never shown.

    The admin offers no delete, but deleting an organization cascades to its rows.
    """

    list_display = [
        "organization",
        "status",
        "from_user_email",
        "recipient_email",
        "initiated_by",
        "created_at",
        "completed_at",
    ]
    list_filter = ["status"]
    list_select_related = ["organization", "initiated_by"]
    search_fields = ["organization__name", "from_user_email", "recipient_email"]
    ordering = ["-created_at"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Rows come from the transfer services only."""
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: models.OrganizationOwnershipTransfer | None = None
    ) -> bool:
        """The audit record is immutable."""
        return False
