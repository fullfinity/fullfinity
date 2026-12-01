# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class FinancialReportDataConsolidation(Model):
    """Route the shared financial-report client action to the consolidation engine
    when a consolidation run is in context, so the group Balance Sheet and Income
    Statement render through the same DrillDownReport UI as per-company reports."""

    __inherit__ = "FinancialReportData"

    consolidation_run = ManyToOne(
        "ConsolidationRun",
        related_name="report_data_records",
        on_delete="SET NULL",
        description="Consolidation Run",
        hint="When set, the report is built from this run's consolidated worksheet.",
    )

    @Model.client_callable
    async def action_get_data(self):
        if self.consolidation_run_id:
            from ._engine import build_consolidated_report, build_consolidation_worksheet
            ConsolidationRun = get_model("ConsolidationRun")
            run = await ConsolidationRun.filter(id=self.consolidation_run_id).first()
            if not run:
                raise UserError("Consolidation run not found.")
            if self.report_type == "Consolidation Worksheet":
                return await build_consolidation_worksheet(run)
            report_type = self.report_type if self.report_type in ("Balance Sheet", "Profit & Loss") else "Balance Sheet"
            return await build_consolidated_report(run, report_type)
        return await super().action_get_data()
