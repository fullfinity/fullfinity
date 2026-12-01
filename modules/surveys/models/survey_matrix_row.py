# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SurveyMatrixRow(Model):
    """A row of a matrix question. The matrix columns are the question's choices,
    so a respondent picks one (or several, if ``allow_multiple``) column per row.
    """

    _verbose_name = "Survey Matrix Row"
    _name_field = "label"
    _order_by = ["sequence ASC", "id ASC"]

    question = ManyToOne(
        "SurveyQuestion", related_name="matrix_rows", required=True,
        on_delete="CASCADE", index=True, description="Question",
    )
    label = Char(max_length=255, required=True, description="Label")
    sequence = Integer(default=10, description="Sequence")
