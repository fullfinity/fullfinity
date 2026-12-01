# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SurveyAnswer(Model):
    """One answered question within a response.

    A single row covers every question type by writing to the column that fits:
    scalar values in ``value_text``/``value_number``/``value_date``, selected
    options in the ``selected_choices`` M2M (its order is the ranking for a
    Ranking question), a matrix in ``matrix_value`` (``{row_id: [choice_ids]}``),
    and a file upload as an attachment. Quiz points land in ``points_earned``.
    """

    _verbose_name = "Survey Answer"
    _name_field = "question"
    _order_by = ["id ASC"]
    _unique_together = [("response", "question")]

    response = ManyToOne(
        "SurveyResponse", related_name="answers", required=True,
        on_delete="CASCADE", index=True, description="Response",
    )
    question = ManyToOne(
        "SurveyQuestion", related_name="answers", required=True,
        on_delete="CASCADE", index=True, description="Question",
    )
    company = ManyToOne(
        "Company", related_name="survey_answers", on_delete="CASCADE",
        description="Company", related_field="response__survey__company",
    )

    value_text = Text(description="Text Value")
    value_number = Float(nullable=True, description="Number Value")
    value_date = Datetime(description="Date Value")
    selected_choices = ManyToMany(
        "SurveyChoice", through="FkSurveyAnswerChoice", related_name="answers",
        description="Selected Options",
    )
    matrix_value = JSON(description="Matrix Value", hint="{row_id: [choice_ids]} for matrix questions.")
    ranking_value = JSON(description="Ranking Value", hint="Ordered choice ids for ranking questions.")
    file = File(description="File Upload")
    skipped = Boolean(default=False, description="Skipped")

    # Quiz scoring
    points_earned = Float(default=0.0, description="Points Earned")
    is_correct = Boolean(default=False, description="Correct")


class FkSurveyAnswerChoice(Model):
    """Through table for ``SurveyAnswer.selected_choices``."""

    survey_answer = ManyToOne(
        "SurveyAnswer", related_name="answer_choices", index=True, on_delete="CASCADE",
    )
    survey_choice = ManyToOne(
        "SurveyChoice", related_name="choice_answers", index=True, on_delete="CASCADE",
    )
