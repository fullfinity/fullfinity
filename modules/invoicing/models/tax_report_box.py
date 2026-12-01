# SPDX-License-Identifier: Apache-2.0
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
    # A shipped box is the authority's own return layout, reloaded from its localization's
    # data file on every update so a change to the form reaches every customer. An edit to
    # it would be undone by the next update without a word, so it is frozen; deleting one
    # is refused by `is_system` itself. There is no "duplicate to customise" here: a copy
    # carrying the same box number would be counted on the return twice.
    _controlled_edits = [{
        "id": "standard_box",
        "condition": "Q(is_system=True)",
        "exclusions": [],
        "message": "This box is part of the official return layout, kept up to date by your "
        "fiscal localization, so it can't be changed here.",
    }]
    _system_protected_message = (
        "This box is part of the official return layout, kept up to date by your fiscal "
        "localization, so it can't be deleted."
    )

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
    is_system = Boolean(
        default=False,
        clone=False,
        description="Standard Box",
        hint="Part of the official return layout shipped with a fiscal localization.",
    )
    whole_units = Boolean(
        default=False,
        description="Whole Units",
        hint="The return takes this box in whole pounds, euros or dollars, without the pence "
        "or cents — the UK's Boxes 6 to 9, Ireland's VAT3.",
    )
    # Whole units are reached two ways, and authorities differ: the UK's VAT100 Boxes 6-9 and
    # Australia's BAS drop the pence or cents; Ireland's VAT3 is stated to the nearest euro.
    # Dropping toward zero is the default because it is what every box did before the choice
    # existed.
    whole_units_rounding = Selection(
        choices=["Drop the Fraction", "Round to Nearest"],
        default="Drop the Fraction",
        description="Whole Units By",
        hint="How the pence or cents are removed: dropped, so 10.99 is reported as 10 (the UK, "
        "Australia), or rounded to the nearest whole unit, a half going up, so 10.50 is "
        "reported as 11 (Ireland).",
    )
    formula = Char(
        max_length=255,
        description="Formula",
        hint="Optional expression over box codes, e.g. B1+B2 or B3-B4. Blank = a summed box.",
    )

    # A box the return fills from the books rather than from tax lines: the period's balance
    # of the accounts playing the named roles and/or of the named account types. Singapore's
    # GST F5 reports net realised exchange differences as exempt supplies (Box 3) and the
    # period's revenue (Box 13) — neither is a tax. Signed as income reads: credit − debit.
    balance_account_roles = Char(
        max_length=255,
        description="Accounts by Role",
        hint="Account roles whose balance this box reports, separated by commas — e.g. "
        "currency_exchange_gain, currency_exchange_loss.",
    )
    balance_account_types = Char(
        max_length=255,
        description="Accounts by Type",
        hint="Account types whose balance this box reports, separated by commas — e.g. "
        "Income, Other Income.",
    )
    balance_absolute = Boolean(
        default=False,
        description="Report Without Sign",
        hint="Report the balance as a positive amount whichever way it falls — the F5's net "
        "exchange gain or loss.",
    )
    # A box the form asks as a question ("Did you import services subject to reverse
    # charge?"): answered Yes when it holds an amount, and the amount is reported with it.
    yes_no = Boolean(
        default=False,
        description="Yes/No Question",
        hint="The return asks this box as a question: Yes when it holds an amount, No when not.",
    )
    # A box the form asks for as a positive figure of what REDUCES the side it is on: input
    # tax credit reversed (India GSTR-3B 4(B)) is booked by taking tax back out of the
    # recoverable account, so its taxes post it negative.
    negate = Boolean(
        default=False,
        description="Reported Negated",
        hint="Report the opposite sign of what the taxes mapped here post — for a box the form "
        "asks as a positive amount of tax taken back, such as input tax credit reversed.",
    )

    # A box can be a part of another, two ways:
    # - a REGIONAL part is one region's share: the UAE VAT201 reports standard-rated supplies
    #   per emirate (Boxes 1a-1g). Taxes map to the total; the return files each supply under
    #   the part whose region is the establishment that made it (the journal's, else the
    #   company's).
    # - a part with NO region is a subset counted in its parent too: the UK's Box 8 (goods to
    #   the EU) is also in Box 6 (all sales). Taxes map to the part.
    parent = ManyToOne(
        "TaxReportBox",
        related_name="parts",
        on_delete="CASCADE",
        description="Part Of",
        hint="The box this one is part of. With a Region, the taxes map to that box and this "
        "one receives its region's share; without one, the taxes map here and the amount "
        "also counts in that box.",
    )
    region_code = Char(
        max_length=10,
        description="Region",
        hint="The ISO 3166-2 code of the region whose supplies this part reports, e.g. AE-DU "
        "for Dubai.",
    )

    # A box reporting accounts by type or role names them in text. A misspelt type or an unknown
    # role would match nothing, and a statutory return would carry a 0 that looks like an
    # answer — so every name must be a real account type or account role, at save.
    async def _check_balance_sources(cls, types, roles):
        from .account import ACCOUNT_TYPES

        for name in [n.strip() for n in (types or "").split(",") if n.strip()]:
            if name not in ACCOUNT_TYPES:
                raise ValidationError(t(
                    "\"{name}\" is not an account type. Use one of: {types}.",
                    name=name, types=", ".join(ACCOUNT_TYPES),
                ))
        wanted = [n.strip() for n in (roles or "").split(",") if n.strip()]
        if wanted:
            with elevate():
                known = {role.identifier for role in await get_model("AccountRole").filter(identifier__in=wanted).all()}
            for name in wanted:
                if name not in known:
                    raise ValidationError(t("\"{name}\" is not an account role.", name=name))

    async def create(cls, records):
        for record in records:
            await cls._check_balance_sources(record.get("balance_account_types"), record.get("balance_account_roles"))
        return await super().create(records)

    async def update(cls, records, **vals):
        if "balance_account_types" in vals or "balance_account_roles" in vals:
            for record in records:
                await cls._check_balance_sources(
                    vals.get("balance_account_types", record.balance_account_types),
                    vals.get("balance_account_roles", record.balance_account_roles),
                )
        return await super().update(records, **vals)

    async def update_shipped_formula(cls, identifier, previous, current):
        """Move a shipped box's formula from `previous` to `current` — only where it still
        reads `previous`. Shipped boxes reload from their data file on every update and
        cannot be edited, so the reload already delivers a new formula and this only
        backstops a database whose data has not been reloaded yet."""
        with elevate():
            box = await cls.filter(identifier=identifier).first()
            if box is not None and box.formula == previous:
                await box.update(formula=current)


class TaxReportBoxMapping(Model):
    """Maps a tax to the return boxes its amount and taxable base report into."""

    __inherit__ = "Tax"

    async def apply_shipped_boxes(cls, module_identifier):
        """Map an existing database's copies of a localization's taxes — and of their
        components — to the return boxes its `data/taxes.yaml` now names.

        Taxes are seeded once, so a pack that rebuilds its return (new boxes, a component
        reported apart) never reaches a database that already had the taxes. Which box a
        tax reports into is the statutory return's layout, not a company's choice, so the
        shipped mapping is applied as it stands. Run once, by the pack. Elevated: a
        migration, across every company."""
        import os
        import yaml as _yaml

        module = await get_model("Module").filter(identifier=module_identifier).first()
        if not module or not module.path:
            return
        path = os.path.join(module.path, "data", "taxes.yaml")
        if not os.path.exists(path):
            return
        with open(path) as fh:
            entries = _yaml.safe_load(fh) or []
        Box = get_model("TaxReportBox")
        boxes = {}

        async def box_id(identifier):
            if not identifier:
                return None
            if identifier not in boxes:
                box = await Box.filter(identifier=identifier).first()
                boxes[identifier] = box.id if box else None
            return boxes[identifier]

        with elevate():
            for entry in entries:
                if not isinstance(entry, dict) or not entry.get("identifier"):
                    continue
                if entry.get("data_type") == "Tax":
                    keys, model = ("tax_box", "base_box", "self_assessed_box", "self_assessed_base_box"), get_model("Tax")
                elif entry.get("data_type") == "TaxDistribution":
                    keys, model = ("tax_box", "base_box", "self_assessed_box"), get_model("TaxDistribution")
                else:
                    continue
                record = await model.filter(identifier=entry["identifier"]).include_archived().first()
                if record is None:
                    continue
                await record.update(**{key: await box_id(entry.get(key)) for key in keys})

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
    # A self-assessed tax is reported twice: as tax recoverable (the boxes above, on the
    # purchase side) and as tax OWED, which most returns put in boxes of their own (German
    # Kz 89/46, the owed side of an intra-community acquisition or reverse-charged service).
    self_assessed_box = ManyToOne(
        "TaxReportBox",
        related_name="self_assessed_amount_taxes",
        on_delete="SET NULL",
        description="Owed Tax Box",
        hint="For a self-assessed tax: the box the tax owed reports into.",
    )
    self_assessed_base_box = ManyToOne(
        "TaxReportBox",
        related_name="self_assessed_base_taxes",
        on_delete="SET NULL",
        description="Owed Tax Base Box",
        hint="For a self-assessed tax: the box the base of the tax owed reports into.",
    )


class TaxDistributionReportBoxes(Model):
    """A component of a tax reports into its own boxes where the return has a column for it.

    One tax can be two taxes in law: an Indian intra-state GST is half central tax (CGST)
    and half state tax (SGST), split across two distribution lines, and GSTR-3B reports each
    in its own column. The tax's own boxes take the whole; a component that names a box here
    reports there instead.

    The taxable base is the tax's as well — CGST and SGST are levied on the same base, so
    their shares of it add up in the tax's base box and it is reported once. A component
    that is a SHARE of the purchase rather than a second tax on all of it names a base box of
    its own: a partly exempt business that claims a reverse-charged service only to the
    extent of its taxable use reports the claimed share with its purchases and the rest
    apart (New Zealand's GST return), each base beside its own tax."""

    __inherit__ = "TaxDistribution"

    tax_box = ManyToOne(
        "TaxReportBox",
        related_name="amount_tax_components",
        on_delete="SET NULL",
        description="Tax Amount Box",
        hint="Statutory box this component's tax reports into. Leave blank to report it "
        "with the rest of the tax, in the tax's own box.",
    )
    base_box = ManyToOne(
        "TaxReportBox",
        related_name="base_tax_components",
        on_delete="SET NULL",
        description="Taxable Base Box",
        hint="Statutory box this component's share of the taxable base reports into, when "
        "the component is a share of the purchase (claimed and not claimed) rather than a "
        "second tax on all of it. Leave blank to report it in the tax's own base box.",
    )
    self_assessed_box = ManyToOne(
        "TaxReportBox",
        related_name="self_assessed_amount_tax_components",
        on_delete="SET NULL",
        description="Owed Tax Box",
        hint="For a self-assessed tax: the box this component of the tax owed reports into. "
        "Leave blank to use the tax's own.",
    )
