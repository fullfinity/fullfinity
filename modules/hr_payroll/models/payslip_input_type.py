# SPDX-License-Identifier: Apache-2.0
import re

from fullfinity.engine.base import *

_CODE = re.compile(r"^[a-z_][a-z0-9_]*$")


class PayslipInputType(Model):
    """A one-off amount payroll knows about — a bonus, a commission, a correction — that
    individual payslips may carry and salary-component formulas may read by its code.

    Declaring the vocabulary is what lets payroll tell an absent amount from a typo. A
    formula naming a DECLARED input reads 0 on every payslip that doesn't carry it (most
    months have no bonus); a formula naming anything that is not declared is refused when
    the component is saved, naming the unknown code. Before this, any code was accepted
    everywhere, so a bonus component failed every payslip without a bonus input, while a
    misspelt code was only discovered at the next pay run."""

    _verbose_name = "Payslip Input Type"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, translate=True, description="Input")
    code = Char(
        max_length=64,
        required=True,
        unique=True,
        description="Code",
        hint="The name a salary component's formula uses for this input, e.g. bonus. "
        "Lowercase letters, digits and underscores.",
    )
    active = Boolean(default=True, description="Active")

    async def create(cls, records):
        for record in records:
            _check_code(record.get("code"))
        return await super().create(records)

    async def update(cls, records, **vals):
        if "code" in vals:
            _check_code(vals["code"])
        return await super().update(records, **vals)


def _check_code(code):
    if code is not None and not _CODE.match(code):
        raise ValidationError(t(
            "Code '{code}' can only contain lowercase letters, digits and underscores, "
            "and can't start with a digit.",
            code=code,
        ))
