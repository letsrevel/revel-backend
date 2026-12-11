"""Unit tests for the FAQ list validation (#1801) and the model clean() guard."""

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from pydantic import ValidationError

from events.models import Event, EventSeries, Organization
from events.utils.faq import MAX_FAQ_ENTRIES, FaqEntry, validate_faq


class TestFaqEntry:
    def test_valid_entry(self) -> None:
        entry = FaqEntry(question="Is there parking?", answer="Yes, **free**.")
        assert entry.question == "Is there parking?"
        assert entry.answer == "Yes, **free**."

    @pytest.mark.parametrize("question", ["", "q" * 201])
    def test_question_length_bounds(self, question: str) -> None:
        with pytest.raises(ValidationError):
            FaqEntry(question=question, answer="ok")

    def test_question_at_max_length(self) -> None:
        assert FaqEntry(question="q" * 200, answer="ok").question == "q" * 200

    @pytest.mark.parametrize("answer", ["", "a" * 2001])
    def test_answer_length_bounds(self, answer: str) -> None:
        with pytest.raises(ValidationError):
            FaqEntry(question="Q?", answer=answer)

    def test_answer_at_max_length(self) -> None:
        assert len(FaqEntry(question="Q?", answer="a" * 2000).answer) == 2000

    def test_answer_is_sanitized(self) -> None:
        entry = FaqEntry(question="Q?", answer="<script>alert(1)</script>**ok**")
        assert "<script>" not in entry.answer
        assert "**ok**" in entry.answer

    def test_question_is_plain_text_and_not_mutated(self) -> None:
        # The frontend escapes the question; the backend keeps it verbatim.
        assert FaqEntry(question="A < B?", answer="ok").question == "A < B?"


class TestValidateFaq:
    def test_none_returns_empty_list(self) -> None:
        assert validate_faq(None) == []

    def test_keeps_order(self) -> None:
        entries = validate_faq([{"question": "B?", "answer": "b"}, {"question": "A?", "answer": "a"}])
        assert [e.question for e in entries] == ["B?", "A?"]

    def test_accepts_max_entries(self) -> None:
        assert len(validate_faq([{"question": "Q?", "answer": "a"}] * MAX_FAQ_ENTRIES)) == MAX_FAQ_ENTRIES

    def test_rejects_more_than_max_entries(self) -> None:
        with pytest.raises(ValidationError):
            validate_faq([{"question": "Q?", "answer": "a"}] * (MAX_FAQ_ENTRIES + 1))

    def test_rejects_unknown_shape(self) -> None:
        with pytest.raises(ValidationError):
            validate_faq([{"answer": "no question"}])


@pytest.mark.django_db
class TestFaqModelField:
    def test_defaults_to_empty_list(self, event: Event, event_series: EventSeries, organization: Organization) -> None:
        for obj in (event, event_series, organization):
            obj.refresh_from_db()
            assert obj.faq == []

    def test_clean_accepts_valid_faq(self, event: Event, event_series: EventSeries, organization: Organization) -> None:
        for obj in (event, event_series, organization):
            obj.faq = [{"question": "Q?", "answer": "A."}]
            obj.full_clean()  # must not raise

    def test_clean_rejects_malformed_faq(
        self, event: Event, event_series: EventSeries, organization: Organization
    ) -> None:
        for obj in (event, event_series, organization):
            obj.faq = [{"question": "", "answer": "A."}]
            with pytest.raises(DjangoValidationError) as exc_info:
                obj.full_clean()
            assert "faq" in exc_info.value.message_dict

    def test_save_rejects_malformed_faq(self, event_series: EventSeries) -> None:
        # TimeStampedModel.save runs full_clean, so a bad list never reaches the database.
        event_series.faq = [{"question": "Q?", "answer": "a" * 2001}]
        with pytest.raises(DjangoValidationError):
            event_series.save(update_fields=["faq", "updated_at"])
