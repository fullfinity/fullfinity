from fullfinity.engine.base import *


class TaxBracketTable(Model):
    """A named progressive-rate table (income-tax slabs, social-insurance bands, …).
    Referenced from a salary-component formula as bracket(base, 'code') — so
    income-tax countries are expressed as data, not hardcoded logic."""

    _verbose_name = "Tax Bracket Table"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Table")
    code = Char(max_length=64, required=True, index=True, description="Code", hint="Called in formulas as code(base).")
    mode = Selection(
        choices=["Progressive", "Piecewise"],
        default="Progressive",
        description="Mode",
        hint="Progressive: rate per band is additive (most income tax / social bands). "
        "Piecewise: find the band the base falls in and evaluate its formula on the "
        "whole base (continuous-formula taxes, e.g. Germany's §32a).",
    )
    active = Boolean(default=True, description="Active")
    brackets = OneToMany("TaxBracket", related_name="table", description="Brackets")


class TaxBracket(Model):
    """One progressive band: `rate`% applies to the portion of the base between
    `from_amount` and `to_amount` (to_amount 0 = no upper limit)."""

    _verbose_name = "Tax Bracket"
    _order_by = ["from_amount ASC"]

    table = ManyToOne("TaxBracketTable", related_name="brackets", required=True, on_delete="CASCADE", description="Table")
    from_amount = Float(default=0.0, description="From")
    to_amount = Float(default=0.0, description="To", hint="0 = no upper limit.")
    rate = Float(default=0.0, description="Rate %", hint="Used in Progressive mode.")
    formula = Char(
        max_length=512,
        description="Formula",
        hint="Piecewise mode: tax for a base in this band, over `base` — e.g. 0.42 * base - 10602.13.",
    )
    sequence = Integer(default=10, description="Sequence")
