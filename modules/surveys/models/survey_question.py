# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._constants import QUESTION_TYPES, DISPLAY_TYPE_CHOICES, SCALE_STYLES, TRIGGER_OPERATORS


class SurveyQuestion(Model):
    """One row of a survey — either a real question or a Section heading.

    ``display_type`` distinguishes the two: a ``Section`` row is a heading that
    collects no answer, groups the questions that follow it, and (when the survey
    enables "sections as pages") starts a new page in the taking flow. For a real
    question, ``question_type`` selects how it renders and which answer column it
    writes to (see ``_constants`` for the type→behaviour groupings).
    """

    _verbose_name = "Survey Question"
    _name_field = "title"
    _order_by = ["sequence ASC", "id ASC"]

    survey = ManyToOne(
        "Survey", related_name="questions", required=True,
        on_delete="CASCADE", index=True, description="Survey",
    )
    display_type = Selection(
        choices=DISPLAY_TYPE_CHOICES, default="Question", required=True,
        description="Row Kind", hint="A Section is a heading/page-break; a Question collects an answer.",
    )
    title = Char(max_length=500, required=True, description="Question")
    description = Text(description="Description", hint="Supporting text shown under the question.")
    hint = Char(max_length=255, description="Hint")
    question_type = Selection(
        choices=QUESTION_TYPES, default="Single Choice", required=True, description="Type",
    )
    required = Boolean(default=False, description="Required")
    sequence = Integer(default=10, description="Sequence")
    placeholder = Char(max_length=255, description="Placeholder")

    # Choice config
    randomize_choices = Boolean(
        default=False, description="Shuffle Choices",
        hint="Show the choices in a different random order to each respondent, so their position doesn't sway the answer.",
    )

    # Scale / rating config
    scale_min = Integer(default=1, description="Scale Min")
    scale_max = Integer(default=5, description="Scale Max")
    scale_style = Selection(choices=SCALE_STYLES, default="Number", description="Scale Style")
    scale_labels = JSON(description="Scale Labels", hint='Optional {"min": "Poor", "max": "Great"} endpoint labels.')

    # Open answer validation (0 = no limit — Float can't be null in this ORM)
    validation_min = Float(nullable=True, description="Min Value/Length", hint="Minimum number, or text length. Leave blank for no limit.")
    validation_max = Float(nullable=True, description="Max Value/Length", hint="Maximum number, or text length. Leave blank for no limit.")
    validation_regex = Char(max_length=255, description="Validation Pattern")

    # Whether the owning survey is a quiz — drives the "Scoring" UI (a plain
    # survey never shows points/scoring on its questions).
    survey_is_quiz = Boolean(related_field="survey__is_quiz", description="Survey Is Quiz")

    # Quiz scoring
    is_scored = Boolean(default=False, description="Scored")
    points = Float(default=1.0, description="Points")
    correct_answer = Char(max_length=500, description="Correct Answer", hint="Expected value for scored text/number questions.")

    # Conditional display (branching)
    conditional = Boolean(default=False, description="Conditional")
    trigger_question = ManyToOne(
        "SurveyQuestion", related_name="dependent_questions", on_delete="SET NULL",
        description="Show when", hint="The earlier question whose answer controls this one.",
        filter="Q(survey=survey)",
    )
    trigger_operator = Selection(choices=TRIGGER_OPERATORS, default="Is", description="Operator")
    trigger_value = Char(max_length=255, description="Value")

    choices = OneToMany(related_model="SurveyChoice", related_name="question", description="Choices", clone=True)
    matrix_rows = OneToMany(related_model="SurveyMatrixRow", related_name="question", description="Matrix Rows", clone=True)
    answers = OneToMany(related_model="SurveyAnswer", related_name="question", description="Answers")

    @Model.validate("trigger_question")
    async def _check_self_trigger(self):
        """Reject a branching rule that points a question at its own answer.

        A full cross-question cycle (A→B→A) and forward references (a question
        triggered by a *later* answer) are additionally rejected at survey-open
        time by ``Survey._assert_valid_branching`` — this catches the common
        footgun immediately on the record.
        """
        if self.trigger_question and self.id and self.trigger_question_id == self.id:
            raise ValidationError("A question cannot depend on its own answer.")
