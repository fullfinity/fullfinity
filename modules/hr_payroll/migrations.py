# SPDX-License-Identifier: Apache-2.0
"""Payroll data migrations — hooks referenced by this module's schema-change ledger
(schema_changes.yaml). Each hook takes ``env`` and is a no-op where it doesn't apply, so it
replays safely once per database via the id clock."""

import logging
import re

from fullfinity.engine.base import elevate

logger = logging.getLogger(__name__)


async def declare_existing_payslip_input_codes(env):
    """Declare a Payslip Input Type for every code payslips already carry.

    Inputs used to be free-form codes. They are now a declared vocabulary: a formula may
    name only declared codes (checked when a component is saved), and a declared code reads
    0 on a payslip without it. Inputs entered before that have a code and no type — left
    alone, the formulas that read them could no longer be saved. Each distinct code gets a
    type named after it, and the inputs are linked to it.
    """
    InputType = env.model_cache.get("PayslipInputType")
    PayslipInput = env.model_cache.get("PayslipInput")
    if InputType is None or PayslipInput is None:
        return
    # Inputs on locked payslips are part of what was paid; linking their type changes no
    # figure, so it runs past the freeze.
    with elevate():
        untyped = await PayslipInput.filter(input_type__isnull=True).all()
        by_code = {}
        for record in untyped:
            # A code that isn't a name (no formula could ever read it) stays as it is.
            if record.code and re.match(r"^[a-z_][a-z0-9_]*$", record.code):
                by_code.setdefault(record.code, []).append(record)
        for code, records in sorted(by_code.items()):
            input_type = await InputType.filter(code=code).first()
            if not input_type:
                label = records[0].name or code.replace("_", " ").title()
                input_type = (await InputType.create(name=label, code=code))[0]
            await PayslipInput.update(records, input_type=input_type.id)
    if by_code:
        logger.info("Declared %d payslip input type(s) for codes already in use.", len(by_code))


# The formula the shipped leave-advance component carried before the advance was valued
# as the salary it pays out early.
_OLD_LEAVE_ADVANCE_FORMULA = "time_off_days * daily_rate"


async def value_leave_advance_as_salary(env):
    """Give the shipped Leave Salary (Advance) component its new formula.

    The data file reloads shipped payroll rules on every update, so the update itself
    already delivers the formula and this finds nothing to do. It stays because a ledger id,
    once recorded, is never removed; it only ever changes the formula the component shipped
    with before, never one set any other way.
    """
    Component = env.model_cache.get("SalaryComponent")
    if Component is None:
        return
    with elevate():
        component = await Component.filter(identifier="hr_payroll_leave_advance_component").first()
        if component and (component.formula or "").strip() == _OLD_LEAVE_ADVANCE_FORMULA:
            await component.update(formula="leave_advance_pay")
            logger.info("Leave salary advances are now valued as the salary they pay early.")
