"""Unit tests for the FAQ list validation (#1801) and the model clean() guard."""

import datetime as dt
import io

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management import call_command
from django.db import models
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

    @pytest.mark.parametrize("question", ["\u200b", "\ufeff", " \u200b "])
    def test_question_of_only_format_characters_is_rejected(self, question: str) -> None:
        with pytest.raises(ValidationError):
            FaqEntry(question=question, answer="ok")

    def test_question_markup_is_plain_text_and_counts(self) -> None:
        # The question is not markup: "<b></b>" is visible text, shown literally by the frontend.
        assert FaqEntry(question="<b></b>", answer="ok").question == "<b></b>"

    @pytest.mark.parametrize("field", ["question", "answer"])
    def test_whitespace_only_is_rejected(self, field: str) -> None:
        with pytest.raises(ValidationError):
            FaqEntry(**{"question": "Q?", "answer": "ok", field: "   "})

    @pytest.mark.parametrize("answer", ["<p> </p>", "<p></p>", "<br>", "&nbsp;", "\u200b", "&#8203;", "<p>\ufeff</p>"])
    def test_answer_of_only_empty_markup_is_rejected(self, answer: str) -> None:
        with pytest.raises(ValidationError):
            FaqEntry(question="Q?", answer=answer)

    def test_answer_that_sanitizes_to_nothing_is_rejected(self) -> None:
        # The length check runs on the sanitized text, so this is a request error, not a failed save.
        with pytest.raises(ValidationError):
            FaqEntry(question="Q?", answer="<script>alert(1)</script>")

    def test_answer_length_is_checked_after_sanitizing(self) -> None:
        # 2000 characters of text plus a stripped tag: valid, because the stored answer fits.
        assert len(FaqEntry(question="Q?", answer="<script>x</script>" + "a" * 2000).answer) == 2000

    def test_answer_markdown_whitespace_is_kept(self) -> None:
        # A leading indented code block and a trailing hard line break are markdown, not noise.
        answer = "    docker run app\n\nThen open the page.  "
        assert FaqEntry(question="  How?  ", answer=answer).answer == answer

    def test_question_is_stripped(self) -> None:
        assert FaqEntry(question="  How?  ", answer="ok").question == "How?"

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

    def test_clean_stores_the_sanitized_answer(self, event_series: EventSeries) -> None:
        # The Django admin JSON widget and plain ORM saves skip the API schema; clean() still sanitizes.
        event_series.faq = [{"question": "Q?", "answer": "<img src=x onerror=alert(1)>**ok**"}]
        event_series.save()
        event_series.refresh_from_db()
        assert "onerror" not in event_series.faq[0]["answer"]
        assert "**ok**" in event_series.faq[0]["answer"]


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Event, EventSeries, Organization])
def test_entity_decode_pass_covers_faq_answers(
    model: type[models.Model], event: Event, event_series: EventSeries, organization: Organization
) -> None:
    """faq/answer is in the markdown JSON-list registry, so the #1772 ``--decode-entities`` pass reaches it."""
    objects: dict[type[models.Model], models.Model] = {
        Event: event,
        EventSeries: event_series,
        Organization: organization,
    }
    obj = objects[model]
    legacy = [{"question": "Q&amp;A?", "answer": "Tom &amp; Jerry"}]
    old = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    model.objects.filter(pk=obj.pk).update(faq=legacy, updated_at=old)  # type: ignore[attr-defined]

    call_command(
        "resanitize_markdown", "--decode-entities", "--before", "2026-06-01T00:00:00+00:00", stdout=io.StringIO()
    )

    stored = model.objects.values_list("faq", flat=True).get(pk=obj.pk)  # type: ignore[attr-defined]
    assert stored[0]["answer"] == "Tom & Jerry"
    assert stored[0]["question"] == "Q&amp;A?"  # plain text: not a registered markdown key
