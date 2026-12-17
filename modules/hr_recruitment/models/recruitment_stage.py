# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RecruitmentStage(Model):
    """An ordered column in the applicant kanban. Data-seeded (New → Hired) and
    editable. The `is_won` stage marks a hire."""

    _verbose_name = "Recruitment Stage"
    _order_by = ["sequence ASC"]

    name = Char(max_length=255, required=True, description="Stage", translate=True)
    sequence = Integer(default=10, description="Sequence")
    is_won = Boolean(default=False, description="Hired", hint="Applicants moved to this stage are hired.")
    fold = Boolean(default=False, description="Collapsed by Default")
    active = Boolean(default=True, description="Active")
