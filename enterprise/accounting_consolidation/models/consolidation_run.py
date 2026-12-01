# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import date

LINE_TYPES = ["Entity", "Elimination", "Adjustment", "NCI", "Equity Pickup", "CTA"]
RATE_KINDS = ["Closing", "Average", "Historical", "-"]


async def _fiscal_year_start_today():
    """First day of the current fiscal year for the company acted for — the natural start of
    a consolidation period (`Configuration.fiscal_year`), never a 1 January of its own."""
    start, _end = await get_model("Configuration").fiscal_year(date.today())
    return start

class ConsolidationRun(Model):
    """One consolidation of a group for a period. Computing it materialises the full
    worksheet: every entity's translated trial balance, intercompany eliminations,
    non-controlling-interest carve-outs, top-side adjustments and the balancing CTA —
    each as a stored ConsolidationLine so the result is queryable, drill-through and
    reproducible (rather than a throwaway in-memory report)."""

    _verbose_name = "Consolidation"
    _name_field = "name"
    _order_by = ["date_to DESC", "name ASC"]

    # A Locked run is frozen — rates, adjustments and figures are signed off and cannot
    # change. The only write on an already-Locked record is action_reset unlocking it
    # (state: Locked -> Draft, non-elevated), so state is the sole exclusion. The Monetary
    # summaries are written only by action_compute, which refuses while Locked; line_count
    # is computed (auto-excluded).
    _controlled_edits = [{"rows": True, "exclusions": ["state"], "condition": "Q(state__in=['Locked'])"}]

    name = Char(max_length=255, required=True, description="Reference",
                hint="e.g. 'FY2026 Group Consolidation' or 'Q1 2026'.")
    group = ManyToOne(
        "ConsolidationGroup",
        related_name="runs",
        required=True,
        on_delete="RESTRICT",
        description="Group",
        hint="The consolidation group being reported — its member entities, ownership, "
        "account mapping and equity accounts drive this run. Locked once computed.",
        searchable=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="consolidation_runs",
        related_field="group__currency",
        on_delete="SET NULL",
        description="Presentation Currency",
        hint="The currency the consolidated figures are reported in. Defaults from the "
        "group; each entity's local balances are translated into it at the rates below.",
    )
    date_from = Date(required=True, description="Period Start",
                     default=lambda self: _fiscal_year_start_today(),
                     hint="First day of the reporting period. P&L (income/expense) balances "
                     "are accumulated from this date through the period end.")
    date_to = Date(required=True, description="Period End / Closing Date",
                   default=lambda self: date.today(),
                   hint="The closing/balance-sheet date. Asset and liability balances are taken "
                   "as of this date and translated at the closing rate.")
    state = Selection(
        choices=["Draft", "Computed", "Locked"],
        default="Draft",
        description="Status",
        hint=(
            "Draft: not yet computed.\n"
            "Computed: worksheet materialised.\n"
            "Locked: frozen (rates and adjustments can no longer change)."
        ),
    )
    computed_at = Datetime(description="Computed At", readonly=True)
    notes = Text(description="Notes")

    lines = OneToMany(related_model="ConsolidationLine", related_name="run")
    rates = OneToMany(related_model="ConsolidationRate", related_name="run")
    adjustments = OneToMany(related_model="ConsolidationAdjustment", related_name="run")

    # Result summary — written by the compute engine (not derived on the fly, so a
    # locked run keeps the exact figures it was signed off on).
    total_assets = Monetary(default=0.0, currency_field="currency", description="Total Assets", readonly=True,
                            hint="Consolidated assets across all entities (after eliminations), in the "
                            "presentation currency. Computed — not editable.")
    total_liabilities = Monetary(default=0.0, currency_field="currency", description="Total Liabilities", readonly=True,
                                 hint="Consolidated liabilities across all entities (after eliminations), in the "
                                 "presentation currency. Computed — not editable.")
    total_equity = Monetary(default=0.0, currency_field="currency", description="Total Equity", readonly=True,
                            hint="Consolidated equity — group share plus non-controlling interest and the CTA. "
                            "Should equal assets minus liabilities when the worksheet ties out.")
    net_income = Monetary(default=0.0, currency_field="currency", description="Net Income", readonly=True,
                          hint="Consolidated profit for the period (income less expenses, after eliminations), "
                          "in the presentation currency.")
    cta_amount = Monetary(default=0.0, currency_field="currency", description="Translation Adjustment (CTA)", readonly=True,
                          hint="Cumulative Translation Adjustment — the equity plug that balances the worksheet "
                          "because assets/liabilities use the closing rate while equity uses historical rates. "
                          "Posted to the group's CTA account.")
    nci_amount = Monetary(default=0.0, currency_field="currency", description="Non-Controlling Interest", readonly=True,
                          hint="The minority owners' share of a partly-owned subsidiary's net assets — the portion "
                          "the group does NOT own (based on each entity's ownership %). Posted to the group's NCI account.")
    nci_net_income = Monetary(
        default=0.0, currency_field="currency", description="NCI Share of Profit", readonly=True,
        hint="The part of the period's consolidated profit that belongs to the minority owners of "
        "partly-owned subsidiaries. Included in the non-controlling interest.",
    )
    elimination_difference = Monetary(
        default=0.0, currency_field="currency", description="Unmatched Intercompany", readonly=True,
        hint="Residual after intercompany eliminations. A non-zero value flags IC balances that don't agree "
        "between entities (timing, unrecorded items) and needs investigating.",
    )
    is_balanced = Boolean(default=False, description="Balanced", readonly=True,
                          hint="True when consolidated assets = liabilities + equity (the worksheet ties out).")
    line_count = Integer(aggregate=Count("lines"), store=False, description="Worksheet Lines")


    # ------------------------------------------------------------------ actions
    async def action_compute(self):
        if self.state == "Locked":
            raise UserError("This consolidation is locked. Reset it to Draft to recompute.")
        from ._engine import compute_run
        await compute_run(self)
        return {"type": "notify", "message": t("Consolidation computed."), "color": "green"}

    async def action_reset(self):
        if self.state == "Locked":
            # Allow unlocking, but make it a deliberate two-step: Locked -> Draft.
            await self.update(state="Draft")
            return {"type": "notify", "message": t("Consolidation unlocked."), "color": "green"}
        ConsolidationLine = get_model("ConsolidationLine")
        await ConsolidationLine.filter(run__id=self.id).delete()
        await self.update(
            state="Draft", computed_at=None, total_assets=0.0, total_liabilities=0.0,
            total_equity=0.0, net_income=0.0, cta_amount=0.0, nci_amount=0.0, nci_net_income=0.0,
            elimination_difference=0.0, is_balanced=False,
        )
        return {"type": "notify", "message": t("Consolidation reset to draft."), "color": "green"}

    async def action_lock(self):
        if self.state != "Computed":
            raise UserError("Compute the consolidation before locking it.")
        await self.update(state="Locked")
        return {"type": "notify", "message": t("Consolidation locked."), "color": "green"}

    async def action_view_worksheet(self):
        return await self._open_statement("Consolidation Worksheet")

    async def action_view_balance_sheet(self):
        return await self._open_statement("Balance Sheet")

    async def action_view_income_statement(self):
        return await self._open_statement("Profit & Loss")

    async def _open_statement(self, report_type):
        from fullfinity.engine.action_builder import get_action
        identifier = {
            "Balance Sheet": "consolidated_balance_sheet_action",
            "Profit & Loss": "consolidated_income_statement_action",
            "Consolidation Worksheet": "consolidated_worksheet_report_action",
        }[report_type]
        return await get_action(
            identifier=identifier,
            ctx={
                "consolidation_run": self.id,
                "report_type": report_type,
                "date_from": str(self.date_from),
                "date_to": str(self.date_to),
                "as_of_date": str(self.date_to),
                "title": f"{report_type} — {self.name}",
            },
        )


class ConsolidationRate(Model):
    """The translation rates a run used for one source currency, expressed as units
    of the group's presentation currency per 1 unit of the source currency. Defaulted
    from the reference company's rate table at compute time and editable before the run
    is locked, so every figure on the worksheet is traceable to an explicit, overridable
    rate (never a hidden lookup)."""

    _verbose_name = "Consolidation Rate"
    _name_field = "currency"
    _order_by = ["currency ASC"]
    _unique_together = [("run", "currency")]

    run = ManyToOne("ConsolidationRun", related_name="rates", required=True, on_delete="CASCADE")
    currency = ManyToOne(
        "Currency", related_name="consolidation_rates", required=True, on_delete="RESTRICT",
        description="Source Currency",
    )
    closing_rate = Float(default=1.0, description="Closing Rate",
                         hint="Rate at period end — applied to assets and liabilities.")
    average_rate = Float(default=1.0, description="Average Rate",
                         hint="Period-average rate — applied to income and expense.")
    historical_rate = Float(default=1.0, description="Historical Rate",
                            hint="Rate when equity was contributed (period-open default) — applied to equity.")
    source = Selection(choices=["Auto", "Manual"], default="Auto", description="Source",
                       hint="Auto: defaulted from the reference company's rates.\nManual: overridden by an analyst.")

    async def update(cls, records, **vals):
        # An analyst editing a rate marks it Manual, so recompute won't silently
        # overwrite it back to the auto default.
        if any(k in vals for k in ("closing_rate", "average_rate", "historical_rate")) and "source" not in vals:
            vals["source"] = "Manual"
        return await super().update(records, **vals)


class ConsolidationLine(Model):
    """One cell of the consolidation worksheet: a signed, debit-positive amount for an
    account, attributable to an entity (or to a group-level step — elimination,
    adjustment, NCI, CTA). Summing amount_group across every line of a run, per account,
    gives the consolidated balance."""

    _verbose_name = "Consolidation Line"
    _name_field = "account_name"
    _order_by = ["account_code ASC", "line_type ASC"]

    run = ManyToOne("ConsolidationRun", related_name="lines", required=True, on_delete="CASCADE")
    entity = ManyToOne(
        "ConsolidationEntity", related_name="consolidation_lines", on_delete="SET NULL",
        description="Entity",
    )
    company = ManyToOne(
        "Company", related_name="consolidation_lines", on_delete="SET NULL", description="Company",
    )
    account = ManyToOne(
        "Account", related_name="consolidation_lines", required=True, on_delete="RESTRICT",
        description="Account",
    )
    account_code = Char(max_length=20, description="Account Code")
    account_name = Char(max_length=255, description="Account")
    account_type = Char(max_length=64, description="Account Type")
    line_type = Selection(choices=LINE_TYPES, default="Entity", description="Type")
    currency_local = ManyToOne(
        "Currency", related_name="consolidation_local_lines", on_delete="SET NULL",
        description="Entity Currency",
        # The computation passes the entity's currency; a line it does not (a group-level
        # step) is in its company's, so the local amount always names one.
        default=lambda self: get_company_currency(self),
    )
    amount_local = Monetary(default=0.0, description="Amount (Local)", currency_field="currency_local",
                         hint="Signed balance (debit positive) in the entity's own currency.")
    rate = Float(default=1.0, description="Rate")
    rate_kind = Selection(choices=RATE_KINDS, default="-", description="Rate Applied")
    amount_group = Monetary(default=0.0, description="Amount (Group)", currency_field="run__currency",
                         hint="Signed balance (debit positive) translated into the group presentation currency.")
    note = Char(max_length=255, description="Note")
