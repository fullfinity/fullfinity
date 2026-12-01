# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SurveyChoice(Model):
    """A selectable option on a question.

    Used as the options of choice/dropdown/ranking questions AND as the *columns*
    of a matrix question (the matrix rows live on ``SurveyMatrixRow``). Quiz
    scoring is per-choice: ``is_correct`` marks a right answer and ``points``
    carries an explicit weight (may be negative to penalise a wrong pick).
    """

    _verbose_name = "Survey Choice"
    _name_field = "label"
    _order_by = ["sequence ASC", "id ASC"]

    question = ManyToOne(
        "SurveyQuestion", related_name="choices", required=True,
        on_delete="CASCADE", index=True, description="Question",
    )
    label = Char(max_length=255, required=True, description="Label")
    sequence = Integer(default=10, description="Sequence")
    image = File(description="Image", hint="Optional image shown with the option.")

    # Drives whether correct-answer/points show on the option (quiz only).
    survey_is_quiz = Boolean(related_field="question__survey__is_quiz", description="Survey Is Quiz")

    # Quiz scoring
    is_correct = Boolean(default=False, description="Correct Answer")
    points = Float(default=0.0, description="Points", hint="Weight awarded when this option is chosen.")
