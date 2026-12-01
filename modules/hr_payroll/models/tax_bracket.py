# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TaxBracketTable(Model):
    """A named progressive-rate table (income-tax slabs, social-insurance bands, …).
    Referenced from a salary-component formula as bracket(base, 'code') — so
    income-tax countries are expressed as data, not hardcoded logic."""

    _verbose_name = "Tax Bracket Table"
    _order_by = ["name ASC"]
    # A standard table holds rates the law sets, reloaded on every update — frozen for the
    # same reason as a standard salary structure.
    _controlled_edits = [{
        "id": "standard_table",
        "condition": "Q(is_system=True)",
        "exclusions": ["active"],
        "message": "This is a standard table, kept up to date with the law by its payroll "
        "localization. Duplicate it to make one of your own.",
    }]
    _system_protected_message = (
        "This is a standard table, kept up to date with the law by its payroll localization, "
        "so it can't be deleted. Archive it instead."
    )

    name = Char(max_length=255, required=True, description="Table")
    code = Char(max_length=64, required=True, index=True, description="Code", hint="Called in formulas as code(base).")
    mode = Selection(
        choices=["Progressive", "Piecewise"],
        default="Progressive",
        description="Mode",
        hint=(
            "Progressive: rate per band is additive (most income tax / social bands).\n"
            "Piecewise: find the band the base falls in and evaluate its formula on the whole base (continuous-formula taxes, e.g. Germany's §32a)."
        ),
    )
    active = Boolean(default=True, description="Active")
    brackets = OneToMany("TaxBracket", related_name="table", description="Brackets", clone=True)
    is_system = Boolean(
        default=False,
        clone=False,
        description="Standard Table",
        hint="Shipped with a payroll localization and kept up to date with the law. "
        "Duplicate it to change it.",
    )

    async def create(cls, records):
        for record in records:
            if record.ctx.get("_from_clone") and record.get("code"):
                # DERIVED: a formula calls a table by its code, so a copy carrying the
                # original's code could never be told apart from it.
                record["code"] = await cls._free_code(record["code"])
        return await super().create(records)

    async def _free_code(cls, code):
        for attempt in range(1, 51):
            candidate = f"{code}_copy" if attempt == 1 else f"{code}_copy{attempt}"
            if not await cls.filter(code=candidate).include_archived().first():
                return candidate
        raise UserError(t("Choose a new code for the copy of this table."))

    @Model.validate("code", "active")
    async def _check_code_unique(self):
        """A formula calls a table by its code: two active tables with one code would leave
        it to chance which of them a payslip uses."""
        for record in self:
            if not record.active or not record.code:
                continue
            clash = await get_model("TaxBracketTable").filter(
                Q(code=record.code) & Q(active=True) & ~Q(id=record.id)
            ).first()
            if clash:
                raise ValidationError(t(
                    "Another active table already uses the code {code}. Formulas call a table "
                    "by its code, so each one needs its own.",
                    code=record.code,
                ))


class TaxBracket(Model):
    """One progressive band: `rate`% applies to the portion of the base between
    `from_amount` and `to_amount` (to_amount 0 = no upper limit)."""

    _verbose_name = "Tax Bracket"
    _order_by = ["from_amount ASC"]
    _controlled_edits = [{
        "id": "standard_bracket",
        "condition": "Q(is_system=True)",
        "exclusions": [],
        "message": "This is a standard rate, kept up to date with the law by its payroll "
        "localization. Duplicate its table to make one of your own.",
    }]
    _system_protected_message = (
        "This is a standard rate, kept up to date with the law by its payroll localization, "
        "so it can't be deleted. Duplicate its table to make one of your own."
    )

    table = ManyToOne("TaxBracketTable", related_name="brackets", required=True, on_delete="CASCADE", description="Table", searchable=True)
    from_amount = Float(default=0.0, description="From")
    to_amount = Float(default=0.0, description="To", hint="0 = no upper limit.")
    rate = Float(default=0.0, description="Rate %", hint="Used in Progressive mode.")
    formula = Char(
        max_length=512,
        description="Formula",
        hint="Piecewise mode: tax for a base in this band, over `base` — e.g. 0.42 * base - 10602.13.",
    )
    sequence = Integer(default=10, description="Sequence")
    is_system = Boolean(default=False, clone=False, description="Standard Rate")

    async def get_display_name(self):
        # No name of its own — identify by the amount band it covers.
        for record in self:
            upper = f"{record.to_amount:g}" if record.to_amount else "∞"
            record.display_name = f"{record.from_amount:g} - {upper}"
