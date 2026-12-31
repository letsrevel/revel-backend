"""Checkboxes of events and ticket tiers (#2071): validation, normalization, copies and the read-only admin."""

import typing as t
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management import call_command
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from pydantic import ValidationError

from accounts.models import RevelUser
from events.models import CheckboxAcceptance, Event, MembershipRecord, Ticket, TicketTier
from events.service.duplication import duplicate_event
from events.utils.checkboxes import MAX_CHECKBOX_TEXT_LENGTH, Checkbox, checkbox_id, validate_checkboxes

DIRTY = "<script>alert(1)</script>I agree"


class TestCheckbox:
    def test_text_is_sanitized_and_required_by_default(self) -> None:
        [box] = validate_checkboxes([{"text": DIRTY}])

        assert box.model_dump() == {"text": "I agree", "required": True}

    @pytest.mark.parametrize(
        "text", ["", "a" * (MAX_CHECKBOX_TEXT_LENGTH + 1), "   ", "\u200b", "<p> </p>", "<script>alert(1)</script>"]
    )
    def test_blank_or_too_long_text_is_rejected(self, text: str) -> None:
        with pytest.raises(ValidationError):
            Checkbox(text=text)

    def test_the_length_limit_applies_to_the_sanitized_text(self) -> None:
        text = "<script>x</script>" + "a" * MAX_CHECKBOX_TEXT_LENGTH

        assert len(Checkbox(text=text).text) == MAX_CHECKBOX_TEXT_LENGTH == 10_000

    def test_at_most_three(self) -> None:
        boxes = [{"text": f"Box {i}"} for i in range(4)]

        assert len(validate_checkboxes(boxes[:3])) == 3
        with pytest.raises(ValidationError):
            validate_checkboxes(boxes)

    def test_the_same_stored_text_twice_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="same text"):
            validate_checkboxes([{"text": "I agree"}, {"text": DIRTY, "required": False}])

    def test_the_id_follows_the_text_only(self) -> None:
        # Pinned: clients and the tokens in sent emails carry the ids, so the formula must not change.
        assert str(checkbox_id("I agree")) == "99955b75-e054-4165-77b8-8fcec811270c"
        assert checkbox_id("I agree") != checkbox_id("I agree.")


@pytest.mark.django_db
class TestModelClean:
    def test_event_and_tier_store_the_normalized_list(self, event: Event, event_ticket_tier: TicketTier) -> None:
        for obj in (event, event_ticket_tier):
            obj.checkboxes = [{"text": DIRTY, "id": "ignored"}]
            obj.save()
            obj.refresh_from_db()

            assert obj.checkboxes == [{"text": "I agree", "required": True}]

    def test_an_invalid_list_is_keyed_on_the_field(self, event: Event, event_ticket_tier: TicketTier) -> None:
        for obj in (event, event_ticket_tier):
            obj.checkboxes = [{"text": ""}]
            with pytest.raises(DjangoValidationError) as exc_info:
                obj.save()

            assert "checkboxes" in exc_info.value.message_dict

    def test_the_entity_decode_covers_definitions_and_leaves_answers(
        self, event: Event, event_ticket_tier: TicketTier, member_user: RevelUser
    ) -> None:
        """Only the ``--decode-entities`` mode of ``resanitize_markdown`` reads markdown in JSON lists."""
        legacy = [{"text": "Cats &amp; dogs", "required": True}]
        Event.objects.filter(pk=event.pk).update(checkboxes=legacy)
        TicketTier.objects.filter(pk=event_ticket_tier.pk).update(checkboxes=legacy)
        acceptance = CheckboxAcceptance.objects.create(
            user=member_user, event=event, answers=legacy, answered_at=timezone.now()
        )

        call_command("resanitize_markdown", decode_entities=True, before=timezone.now().isoformat())

        event.refresh_from_db()
        event_ticket_tier.refresh_from_db()
        acceptance.refresh_from_db()
        assert event.checkboxes == event_ticket_tier.checkboxes == [{"text": "Cats & dogs", "required": True}]
        assert acceptance.answers == legacy

    def test_duplication_copies_the_boxes(self, event: Event, event_ticket_tier: TicketTier) -> None:
        event.checkboxes = [{"text": "Event box", "required": False}]
        event.requires_ticket = True
        event.save()
        event_ticket_tier.checkboxes = [{"text": "Tier box", "required": True}]
        event_ticket_tier.save()

        copy = duplicate_event(event, "Copy", event.start + timedelta(days=7))

        assert copy.checkboxes == event.checkboxes
        assert copy.ticket_tiers.get(name=event_ticket_tier.name).checkboxes == event_ticket_tier.checkboxes


@pytest.mark.django_db
class TestAcceptanceAdmin:
    @pytest.fixture(autouse=True)
    def _plain_static_files(self, settings: t.Any) -> None:
        settings.STORAGES = {
            **settings.STORAGES,
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }

    @pytest.fixture
    def acceptance(self, event: Event, member_user: RevelUser) -> CheckboxAcceptance:
        return CheckboxAcceptance.objects.create(
            user=member_user, event=event, answers=[{"text": "I agree"}], answered_at=timezone.now()
        )

    def test_view_only(self, admin_client: Client, acceptance: CheckboxAcceptance) -> None:
        name = "admin:events_checkboxacceptance_{}"

        assert admin_client.get(reverse(name.format("changelist"))).status_code == 200
        change = admin_client.get(reverse(name.format("change"), args=[acceptance.pk]))
        assert change.status_code == 200
        assert b'name="answers"' not in change.content
        assert admin_client.get(reverse(name.format("add"))).status_code == 403
        assert admin_client.get(reverse(name.format("delete"), args=[acceptance.pk])).status_code == 403

    @pytest.mark.parametrize(
        "model,field", [("membershiprecord", "accepted_checkboxes"), ("ticket", "checkbox_acceptance")]
    )
    def test_the_answers_of_a_ticket_and_a_register_entry_are_read_only(
        self,
        admin_client: Client,
        acceptance: CheckboxAcceptance,
        event_ticket_tier: TicketTier,
        model: str,
        field: str,
    ) -> None:
        event, user = event_ticket_tier.event, acceptance.user
        obj: t.Any
        if model == "ticket":
            obj = Ticket.objects.create(
                event=event, tier=event_ticket_tier, user=user, guest_name="Ann", checkbox_acceptance=acceptance
            )
        else:
            obj = MembershipRecord.objects.create(
                organization=event.organization,
                user=user,
                full_name="Ann",
                source=MembershipRecord.Source.TICKET,
                kind=MembershipRecord.Kind.TEMPORARY,
                valid_from=event.start,
                valid_until=event.end,
                accepted_checkboxes=acceptance.answers,
            )

        page = admin_client.get(reverse(f"admin:events_{model}_change", args=[obj.pk]))

        assert page.status_code == 200
        assert field in page.context["adminform"].readonly_fields
        assert field not in page.context["adminform"].form.fields

    @pytest.mark.parametrize("owner", ["user", "event"])
    def test_a_cascade_from_the_admin_still_deletes(
        self,
        admin_client: Client,
        acceptance: CheckboxAcceptance,
        owner: str,
        django_capture_on_commit_callbacks: t.Any,
    ) -> None:
        target: t.Any = getattr(acceptance, owner)
        url = reverse(f"admin:{target._meta.app_label}_{target._meta.model_name}_delete", args=[target.pk])

        with django_capture_on_commit_callbacks(execute=True):  # a user delete runs as a task after commit
            response = admin_client.post(url, {"post": "yes"})

        assert response.status_code == 302
        assert not CheckboxAcceptance.objects.filter(pk=acceptance.pk).exists()

    def test_the_tier_change_page_saves_as_rendered(self, admin_client: Client, event_ticket_tier: TicketTier) -> None:
        """The edit guard compares the hidden initial JSON of ``checkboxes``, as a browser posts it (CRLF)."""
        event_ticket_tier.checkboxes = [{"text": "Line one\nLine two", "required": False}]
        event_ticket_tier.save()
        url = reverse("admin:events_tickettier_change", args=[event_ticket_tier.pk])
        data: dict[str, t.Any] = {}
        for field in admin_client.get(url).context["adminform"].form:
            value = field.value()
            if value is None or value is False:
                continue
            data[field.html_name] = value.replace("\n", "\r\n") if isinstance(value, str) else value
            if field.field.show_hidden_initial:
                data[field.html_initial_name] = data[field.html_name]

        response = admin_client.post(url, {**data, "name": "Renamed"})

        assert response.status_code == 302, response.context["adminform"].form.errors
        event_ticket_tier.refresh_from_db()
        assert event_ticket_tier.name == "Renamed"
        assert event_ticket_tier.checkboxes == [{"text": "Line one\nLine two", "required": False}]
