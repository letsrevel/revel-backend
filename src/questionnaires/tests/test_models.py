"""test_models.py: Unit tests for the questionnaire models."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError

from questionnaires import exceptions
from questionnaires.models import (
    MultipleChoiceAnswer,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireSection,
    QuestionnaireSubmission,
)


@pytest.mark.django_db
def test_questionnaire_creation_and_manager(questionnaire: Questionnaire) -> None:
    """Test that a Questionnaire can be created successfully."""
    assert questionnaire.pk is not None
    assert questionnaire.name == "Test Questionnaire"
    assert Questionnaire.objects.count() == 1


@pytest.mark.django_db
def test_submission_status_change_sets_submitted_at(draft_submission: QuestionnaireSubmission) -> None:
    """Test that moving a submission to SUBMITTED sets the `submitted_at` timestamp."""
    assert draft_submission.submitted_at is None
    draft_submission.status = QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY
    draft_submission.save()  # this will set submitted_at
    draft_submission.refresh_from_db()
    assert draft_submission.submitted_at is not None


@pytest.mark.django_db
def test_unique_draft_submission_constraint(user: AbstractUser, questionnaire: Questionnaire) -> None:
    """Test that a user can only have one draft submission per questionnaire."""
    QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire, status="draft")  # type: ignore[misc]
    with pytest.raises(ValidationError):
        QuestionnaireSubmission(user=user, questionnaire=questionnaire, status="draft").full_clean()  # type: ignore[misc]


@pytest.mark.django_db
def test_multiple_submitted_submissions_allowed(user: AbstractUser, questionnaire: Questionnaire) -> None:
    """Test that a user CAN have multiple submitted submissions."""
    QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire, status="ready")  # type: ignore[misc]
    second_submission = QuestionnaireSubmission(user=user, questionnaire=questionnaire, status="ready")  # type: ignore[misc]
    second_submission.full_clean()
    second_submission.save()
    assert QuestionnaireSubmission.objects.count() == 2


@pytest.mark.django_db
def test_section_cannot_belong_to_different_questionnaire(
    section: QuestionnaireSection, another_questionnaire: Questionnaire
) -> None:
    """Test the BaseQuestion clean method for cross-questionnaire section assignment."""
    with pytest.raises(exceptions.CrossQuestionnaireSectionError):
        question = MultipleChoiceQuestion(questionnaire=another_questionnaire, section=section, question="Q?")
        question.clean()


@pytest.mark.django_db
def test_section_can_belong_to_correct_questionnaire(
    questionnaire: Questionnaire, section: QuestionnaireSection
) -> None:
    """Test that a question can be validly assigned to a section from the same questionnaire."""
    question = MultipleChoiceQuestion(questionnaire=questionnaire, section=section, question="Q?")
    question.clean()
    assert question.section == section


@pytest.mark.django_db
def test_single_answer_question_allows_multiple_correct_options(
    single_answer_mc_question: MultipleChoiceQuestion,
) -> None:
    """Test that a single-answer question CAN have multiple correct options.

    allow_multiple_answers controls how many options a guest can *select*,
    not how many options the organizer can mark as correct.
    """
    MultipleChoiceOption.objects.create(question=single_answer_mc_question, option="Green", is_correct=True)
    MultipleChoiceOption.objects.create(question=single_answer_mc_question, option="Blue", is_correct=True)
    assert single_answer_mc_question.options.filter(is_correct=True).count() == 2


@pytest.mark.django_db
def test_multi_answer_question_allows_multiple_correct_options(
    multi_answer_mc_question: MultipleChoiceQuestion,
) -> None:
    """Test that a multi-answer question CAN have multiple correct options."""
    MultipleChoiceOption.objects.create(question=multi_answer_mc_question, option="Green", is_correct=True)
    MultipleChoiceOption.objects.create(question=multi_answer_mc_question, option="Blue", is_correct=True)
    assert multi_answer_mc_question.options.filter(is_correct=True).count() == 2


@pytest.mark.django_db
def test_disallowed_multiple_answers_for_single_answer_question(
    draft_submission: QuestionnaireSubmission,
    single_answer_mc_question: MultipleChoiceQuestion,
    correct_option: MultipleChoiceOption,
    incorrect_option: MultipleChoiceOption,
) -> None:
    """Test that a user cannot submit two answers for a single-answer question."""
    MultipleChoiceAnswer.objects.create(
        submission=draft_submission, question=single_answer_mc_question, option=correct_option
    )
    with pytest.raises(exceptions.DisallowedMultipleAnswersError):
        second_answer = MultipleChoiceAnswer(
            submission=draft_submission, question=single_answer_mc_question, option=incorrect_option
        )
        second_answer.clean()


@pytest.mark.django_db
def test_can_update_existing_answer_for_single_answer_question(
    draft_submission: QuestionnaireSubmission,
    single_answer_mc_question: MultipleChoiceQuestion,
    correct_option: MultipleChoiceOption,
    incorrect_option: MultipleChoiceOption,
) -> None:
    """
    Test that updating an existing answer for a single-answer question does not
    trigger a DisallowedMultipleAnswersError.
    """
    # 1. Create the initial answer
    initial_answer = MultipleChoiceAnswer.objects.create(
        submission=draft_submission,
        question=single_answer_mc_question,
        option=incorrect_option,  # User initially chose the wrong option
    )
    assert initial_answer.option == incorrect_option

    # 2. Now, the user changes their mind and selects the correct option.
    # We are updating the existing answer instance.
    initial_answer.option = correct_option

    initial_answer.full_clean()
    initial_answer.save()

    # 3. Verify the update was successful.
    initial_answer.refresh_from_db()
    assert initial_answer.option == correct_option
    assert (
        MultipleChoiceAnswer.objects.filter(submission=draft_submission, question=single_answer_mc_question).count()
        == 1
    )


@pytest.mark.django_db
def test_unique_answer_option_constraint(
    draft_submission: QuestionnaireSubmission,
    single_answer_mc_question: MultipleChoiceQuestion,
    correct_option: MultipleChoiceOption,
) -> None:
    """Test that a user cannot select the same option twice for the same question/submission."""
    MultipleChoiceAnswer.objects.create(
        submission=draft_submission, question=single_answer_mc_question, option=correct_option
    )
    with pytest.raises(ValidationError):
        duplicate_answer = MultipleChoiceAnswer(
            submission=draft_submission, question=single_answer_mc_question, option=correct_option
        )
        duplicate_answer.clean()


@pytest.mark.django_db
@pytest.mark.parametrize("value", [timedelta(seconds=-1), timedelta(days=-1)])
def test_negative_can_retake_after_fails_full_clean(questionnaire: Questionnaire, value: timedelta) -> None:
    """Django admin runs full_clean, so a negative cooldown is refused there too (#1791)."""
    questionnaire.can_retake_after = value
    with pytest.raises(ValidationError) as exc:
        questionnaire.full_clean()
    assert "can_retake_after" in exc.value.message_dict


@pytest.mark.django_db
@pytest.mark.parametrize("value", [None, timedelta(0), timedelta(hours=1)])
def test_null_zero_and_positive_can_retake_after_pass_full_clean(
    questionnaire: Questionnaire, value: timedelta
) -> None:
    questionnaire.can_retake_after = value
    questionnaire.full_clean()


@pytest.mark.django_db
def test_backfill_clamps_stored_negative_cooldown_so_full_save_works(questionnaire: Questionnaire) -> None:
    """A stored negative would make every full save fail the new validator; the backfill sets it to zero (#1791)."""
    import importlib

    from django.apps import apps as django_apps

    migration = importlib.import_module("questionnaires.migrations.0016_backfill_negative_can_retake_after")
    Questionnaire.objects.filter(pk=questionnaire.pk).update(can_retake_after=timedelta(days=-1))
    questionnaire.refresh_from_db()
    with pytest.raises(ValidationError):
        questionnaire.save()

    migration.clamp_negative_cooldowns(django_apps, None)

    questionnaire.refresh_from_db()
    assert questionnaire.can_retake_after == timedelta(0)
    questionnaire.save()
