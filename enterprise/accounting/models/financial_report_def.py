# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

# How a report is computed/presented. Drives the default date mode and which
# comparison rules apply; the report engine dispatches on this.
REPORT_KINDS = ["Balance Sheet", "Profit & Loss", "Cash Flow", "Tax Return", "Custom"]

# Line computation engines (how a line's value is produced).
LINE_ENGINES = ["Group", "Accounts", "Formula", "Tax Tag", "Header"]

# Presentation style -> maps to the server-driven tree node `type` consumed by the
# DrillDownReport frontend: header/line -> section|account, subtotal, total -> summary.
LINE_STYLES = ["Header", "Line", "Subtotal", "Total"]

# Sign handling so liabilities/income/equity present positive without per-report code.
LINE_SIGNS = ["Debit - Credit", "Credit - Debit", "As-is"]
LINE_PERIODS = ["Report Period", "Current Fiscal Year", "Earlier Fiscal Years"]


class FinancialReport(Model):
    """A data-defined financial report: an ordered tree of lines, each computed by an
    engine. Replaces the hardcoded `_build_*` builders. The report engine walks the
    lines and emits the same server-driven tree the DrillDownReport frontend already
    renders, so custom reports render with zero frontend changes.

    Standard reports ship as `is_system` seed data (deletion blocked by the ORM
    _system_protected guard); customers duplicate-and-customize or build their own.
    """

    _verbose_name = "Financial Report"
    _name_field = "name"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Report Name", translate=True)
    code = Char(max_length=64, description="Code", hint="Stable handle (unique).")
    report_kind = Selection(
        choices=REPORT_KINDS,
        default="Custom",
        required=True,
        description="Report Kind",
        hint="Sets the default date mode and which comparison rules apply.",
    )
    date_mode = Selection(
        choices=["As of Date", "Date Range"],
        default="Date Range",
        description="Date Mode",
        hint="As of Date: balances at a date (Balance Sheet)\nDate Range: movement over a period (P&L).",
    )
    report_format = Selection(
        choices=["Tree", "Table", "Ledger"],
        default="Tree",
        description="Format",
    )
    localization = ManyToOne(
        "Module",
        related_name="financial_reports",
        on_delete="SET NULL",
        description="Fiscal Localization",
        hint="Set on statutory reports; the report shows for a company filing under this l10n_* module.",
    )
    company = ManyToOne(
        "Company",
        related_name="financial_reports",
        on_delete="CASCADE",
        description="Company",
        hint="Leave blank to share across all companies.",
    )
    active = Boolean(default=True, description="Active")
    sequence = Integer(default=10, description="Sequence")
    show_in_menu = Boolean(
        default=True,
        description="Show in Reports Menu",
        hint="List this report under Accounting → Reports.",
    )
    lines = OneToMany(related_model="FinancialReportLine", related_name="report", clone=True)
    is_system = Boolean(
        default=False,
        description="Standard Report",
        hint="Shipped/standard report — edit via Duplicate & Customize; cannot be deleted.",
    )

    async def run(self, *, date_from=None, date_to=None, as_of_date=None, company_id=None, comparison="None"):
        """Compute this report into the server-driven report tree (DrillDownReport shape)."""
        # Imported lazily: the engine imports sibling model helpers, so deferring avoids
        # a load-time import cycle.
        from ._report_engine import build_report

        return await build_report(
            self,
            date_from=date_from,
            date_to=date_to,
            as_of_date=as_of_date,
            company_id=company_id,
            comparison=comparison,
        )

    async def validate_formula(self, formula):
        """Validate a candidate formula against this report's line codes.

        Returns {"ok": True} or {"ok": False, "error": "..."}. Used to check a
        formula before saving (referenced codes must be other lines in this report;
        the expression must parse under the sandbox).
        """
        from fullfinity.engine.safe_eval import extract_names

        FinancialReportLine = get_model("FinancialReportLine")
        lines = await FinancialReportLine.filter(report=self.id).all()
        codes = {ln.code for ln in lines if ln.code}
        try:
            names = extract_names(formula or "")
            unknown = names - codes
            if unknown:
                return {"ok": False, "error": f"Unknown line code(s): {', '.join(sorted(unknown))}"}
            safe_eval(formula, {n: 0.0 for n in names})
        except FormulaError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True}

    # ---- Per-report menu under Accounting -> Reports -----------------------------
    # Each report (with show_in_menu) gets its own Reports-menu entry, mirroring the
    # one-entry-per-report UX of the standard reports. Menus are records, so they are
    # generated/removed alongside the report.

    async def create(cls, records):
        result = await super().create(records)
        for report in result:
            await report._sync_report_menu()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if any(k in vals for k in ("show_in_menu", "name", "active", "date_mode", "sequence")):
            for report in records:
                await report._sync_report_menu()
        return result

    async def delete(cls, records):
        for report in records:
            await report._remove_report_menu()
        return await super().delete(records)

    async def _sync_report_menu(self):
        # Standard (is_system) reports — the built-in statements AND statutory variants —
        # are surfaced through the CURATED Reports menus (Profit & Loss / Balance Sheet),
        # which resolve to the right variant at runtime. They must never auto-generate
        # their own menu, or you get duplicates ("Profit & Loss" + "Profit & Loss (UK
        # Statutory)"). Only user-created custom reports get an auto-menu.
        if self.is_system or not self.show_in_menu or not self.active:
            await self._remove_report_menu()
            return
        WindowAction = get_model("WindowAction")
        UiMenu = get_model("UiMenu")
        ModelRegistry = get_model("ModelRegistry")

        frd = await ModelRegistry.filter(model="FinancialReportData").first()
        parent = await UiMenu.filter(identifier="invoicing_reports_menu").first()
        if not frd or not parent:
            return  # environment not ready (e.g. invoicing Reports menu absent)

        ctx = {
            "financial_report": self.id,
            "date_mode": self.date_mode,
            "title": self.name,
            "show_comparison": self.report_kind in ("Profit & Loss", "Balance Sheet", "Cash Flow"),
        }
        action, _ = await WindowAction.get_or_create(
            identifier=f"financial_report_action_{self.id}",
            defaults={
                "name": self.name,
                "model": frd.id,
                "module": "accounting",
                "type": "Client",
                "client_action": "FinancialReport",
                "action_ctx": ctx,
            },
        )
        await action.update(name=self.name, action_ctx=ctx)
        await UiMenu.get_or_create(
            identifier=f"financial_report_menu_{self.id}",
            defaults={
                "name": self.name,
                "parent": parent.id,
                "action": action.id,
                "module": "accounting",
                "sequence": 100 + (self.sequence),
            },
        )

    async def _remove_report_menu(self):
        UiMenu = get_model("UiMenu")
        WindowAction = get_model("WindowAction")
        await UiMenu.filter(identifier=f"financial_report_menu_{self.id}").delete()
        await WindowAction.filter(identifier=f"financial_report_action_{self.id}").delete()


class FinancialReportLine(Model):
    """One line of a financial report. Computed by its `engine`; nests via `parent`."""

    _verbose_name = "Financial Report Line"
    _name_field = "label"
    _order_by = ["sequence ASC"]

    report = ManyToOne(
        "FinancialReport",
        related_name="lines",
        on_delete="CASCADE",
        required=True,
        description="Report",
    )
    parent = ManyToOne(
        "FinancialReportLine",
        related_name="children",
        on_delete="CASCADE",
        description="Parent Line",
    )
    sequence = Integer(default=10, description="Sequence")
    code = Char(
        max_length=64,
        description="Code",
        hint="Referenceable in formulas of other lines (e.g. 'revenue', 'cogs').",
    )
    label = Char(max_length=255, required=True, description="Label")
    style = Selection(
        choices=LINE_STYLES,
        default="Line",
        description="Style",
        hint="Header/Line/Subtotal/Total — controls presentation in the report tree.",
    )
    engine = Selection(
        choices=LINE_ENGINES,
        default="Group",
        required=True,
        description="Engine",
        hint="How this line's value is computed.",
    )
    sign = Selection(
        choices=LINE_SIGNS,
        default="Debit - Credit",
        description="Sign",
        hint="Present the natural balance positive (e.g. income/liabilities use Credit - Debit).",
    )

    # Engine-specific inputs (only the one matching `engine` is used).
    group = ManyToOne(
        "AccountGroup",
        related_name="report_lines",
        on_delete="SET NULL",
        description="Account Group",
        hint="engine=group: sum the accounts of this group (and descendants).",
    )
    accounts = ManyToMany(
        "Account",
        through="FkFinancialReportLineAccount",
        related_name="report_lines",
        description="Accounts",
        hint="engine=accounts: sum this explicit set of accounts.",
    )
    formula = Char(
        max_length=255,
        description="Formula",
        hint="engine=formula: expression over other lines' codes, e.g. 'revenue - cogs'.",
    )
    tax_tag = Char(
        max_length=64,
        description="Tax Box / Tag",
        hint="engine=tax_tag: sum tax lines mapped to this statutory box code.",
    )

    # Which postings the line sums, relative to the company's FISCAL year (not 1 January):
    # the report's own period, or — on a balance sheet, where equity splits profit into
    # this year's and earlier years' — just the current fiscal year to the report date, or
    # everything before it. Only Group and Accounts lines read it.
    period = Selection(
        choices=LINE_PERIODS,
        default="Report Period",
        description="Period",
        hint="Report Period: the dates the report is run for. Current Fiscal Year: from the "
        "start of the fiscal year containing the report date. Earlier Fiscal Years: "
        "everything before that start (e.g. retained earnings).",
    )

    show_total = Boolean(default=False, description="Show Total")
    is_system = Boolean(default=False, description="Standard Line")

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        return result

    @Model.validate("engine", "formula")
    async def _validate_formula(self):
        # A formula line must carry a formula. References to other line codes are
        # resolved (with cycle/missing-name errors) by the engine at compute time.
        if self.engine == "Formula" and not (self.formula or "").strip():
            raise ValidationError("A formula line needs a formula expression.")


class FkFinancialReportLineAccount(Model):
    financial_report_line = ManyToOne("FinancialReportLine", related_name="line_account_links", on_delete="CASCADE")
    account = ManyToOne("Account", related_name="report_line_account_links", on_delete="CASCADE")
