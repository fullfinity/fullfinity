from fullfinity.engine.base import *


class TaxReportBox(Model):
    """A numbered box/line on a statutory tax return (e.g. UK VAT100 Box 1).

    Taxes map their tax amount and/or taxable base to a box; derived boxes (totals,
    net) carry a formula over other boxes' codes (referenced as B<code>, e.g.
    "B1+B2" or "B3-B4"). The generic Tax Return aggregates posted tax lines into
    these boxes for the period.

    Each box belongs to a fiscal-localization module (l10n_*), which is the
    per-company discriminator: a company's Tax Return uses the boxes of the
    localization selected in its invoicing configuration (`fiscal_localization`),
    not its address country — so a company can file under a regime different from
    where it is registered (mirrors the company's per-company chart-template selection).
    """

    _verbose_name = "Tax Report Box"
    _order_by = ["sequence ASC"]

    code = Char(max_length=16, required=True, description="Box", hint="e.g. 1, 4, 5")
    name = Char(max_length=255, required=True, description="Label")
    localization = ManyToOne(
        "Module",
        related_name="tax_report_boxes",
        required=True,
        on_delete="CASCADE",
        description="Fiscal Localization",
        hint="The l10n_* module this box layout belongs to (e.g. l10n_gb).",
    )
    sequence = Integer(default=10, description="Sequence")
    formula = Char(
        max_length=255,
        description="Formula",
        hint="Optional expression over box codes, e.g. B1+B2 or B3-B4. Blank = a summed box.",
    )


class TaxReportBoxMapping(Model):
    """Maps a tax to the return boxes its amount and taxable base report into."""

    __inherit__ = "Tax"

    tax_box = ManyToOne(
        "TaxReportBox",
        related_name="amount_taxes",
        on_delete="SET NULL",
        description="Tax Amount Box",
        hint="Statutory box the tax amount reports into.",
    )
    base_box = ManyToOne(
        "TaxReportBox",
        related_name="base_taxes",
        on_delete="SET NULL",
        description="Taxable Base Box",
        hint="Statutory box the taxable base reports into.",
    )
