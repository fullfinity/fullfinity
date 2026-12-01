# SPDX-License-Identifier: Apache-2.0
"""Project billing — the sales-order-driven path.

Billable time is invoiced through the sale order, not off the project: logged
hours on a task push into the linked order line's delivered quantity (priced
from the customer's pricelist), and the order's Create-Invoice flow bills it.
This module therefore keeps only what's intrinsic to the *project* side —
internal cost rate and the profitability roll-up. The order linkage lives in
sale_project.py.
"""

from fullfinity.engine.base import *


class ProjectBilling(Model):
    """Profitability for a project: internal cost vs invoiced revenue."""

    __inherit__ = "Project"

    # The five figures below are gated to project managers. `Field(groups=...)` is the gate
    # that actually withholds them: serialize() drops the value per record and the aggregate
    # / group-by paths refuse them by name, so the numbers never reach the browser. A
    # `groups:` on the view node is presentation only — the arch node is hidden client-side
    # while the values still ship in the record payload — so it is the complement, not the
    # control.
    #
    # All five together, not the sensitive-looking two: margin is revenue minus cost, so
    # gating any subset hands the rest back by subtraction. Until now none was gated, and a
    # project's record rule lets every member of the team read the project — so a contractor
    # on one task could read the company's internal cost per hour and the project's margin.
    timesheet_cost_rate = Monetary(
        default=0.0,
        description="Cost / Hour",
        hint="Internal cost per logged hour, used for profitability.",
        currency_field="currency",
        groups=["projects_manager_group"],
    )
    # Currency the cost/revenue figures are in — the project's own company's.
    currency = ManyToOne(
        "Currency",
        related_name="projects_currency",
        description="Currency",
        related_field="company__currency",
        store=False,
        on_delete="SET NULL",
    )

    # === Profitability (revenue vs cost) ===
    project_cost = Monetary(
        default=0.0,
        description="Cost",
        calculate="compute_profitability",
        store=False,
        currency_field="currency",
        groups=["projects_manager_group"],
    )
    project_revenue = Monetary(
        default=0.0,
        description="Invoiced",
        calculate="compute_profitability",
        store=False,
        currency_field="currency",
        groups=["projects_manager_group"],
    )
    project_margin = Monetary(
        default=0.0,
        description="Margin",
        calculate="compute_profitability",
        store=False,
        currency_field="currency",
        groups=["projects_manager_group"],
    )
    project_margin_percent = Float(
        default=0.0,
        description="Margin %",
        calculate="compute_profitability",
        store=False,
        groups=["projects_manager_group"],
    )

    @Model.calculate("tasks")
    async def compute_profitability(self):
        Timesheet = get_model("Timesheet")
        ProjectTask = get_model("ProjectTask")
        SaleOrderLine = get_model("SaleOrderLine")
        for record in self:
            if not record.id:
                record.project_cost = record.project_revenue = 0.0
                record.project_margin = record.project_margin_percent = 0.0
                continue

            # Cost = all logged hours × the internal cost rate. Only the total is wanted,
            # so the database adds it up — the rows never cross the wire.
            hours = await Timesheet.filter(project__id__eq=record.id).sum("hours") or 0
            record.project_cost = round(hours * record.timesheet_cost_rate, 2)

            # Revenue = invoiced amount of the order lines this project's tasks
            # deliver (qty invoiced × net unit price).
            line_ids = {
                line_id
                for line_id in await ProjectTask.filter(project__id__eq=record.id)
                .values_list("sale_line", flat=True)
                .all()
                if line_id
            }
            revenue = 0.0
            if line_ids:
                lines = await SaleOrderLine.filter(id__in=list(line_ids)).all()
                revenue = sum(
                    l.qty_invoiced * l.unit_price * (1 - l.discount / 100) for l in lines
                )
            record.project_revenue = round(revenue, 2)

            record.project_margin = round(record.project_revenue - record.project_cost, 2)
            record.project_margin_percent = (
                round(record.project_margin / record.project_revenue * 100, 1) if record.project_revenue else 0.0
            )


class ProjectTimesheetBilling(Model):
    """Billing behaviour for task timesheets.

    Logged hours roll up into the delivered quantity of the order line linked to
    the timesheet's task (only billable hours count), so the order invoices the
    time actually spent. The `is_billable` flag itself is provided by
    `timesheet_invoicing`; this layer only reacts to task-linked timesheets.
    """

    __inherit__ = "Timesheet"

    async def create(cls, records):
        result = await super().create(records)
        await cls._resync_task_delivery({r.task_id for r in result if r.task_id})
        return result

    async def update(cls, records, **vals):
        affected = {r.task_id for r in records if r.task_id}
        result = await super().update(records, **vals)
        affected |= {r.task_id for r in records if r.task_id}  # capture re-assignments
        await cls._resync_task_delivery(affected)
        return result

    async def delete(cls, records):
        affected = {r.task_id for r in records if r.task_id}
        result = await super().delete(records)
        await cls._resync_task_delivery(affected)
        return result

    @staticmethod
    async def _resync_task_delivery(task_ids):
        """Push Σ billable hours of each task into its linked order line.

        Hours are recorded in hours; the line's delivered quantity is expressed
        in the line's UoM (timesheet-tracked products should sell in an
        hours-based unit, so this converts via the time category's base).
        """
        task_ids = {t for t in task_ids if t}
        if not task_ids:
            return
        ProjectTask = get_model("ProjectTask")
        Timesheet = get_model("Timesheet")
        SaleOrderLine = get_model("SaleOrderLine")
        UoMCategory = get_model("UoMCategory")
        time_category = await UoMCategory.filter(identifier="uom_category_time").first()
        time_category_id = time_category.id if time_category else None
        # Rolling logged hours into the order line's delivered quantity is system bookkeeping
        # that a timesheet is *entitled* to trigger — the person logging time (a consultant)
        # isn't a salesperson and must not need sale-order write access for their entry to
        # save. So run the sync elevated, the same way billing side effects are minted.
        with elevate():
            for tid in task_ids:
                task = await ProjectTask.filter(id=tid).prefetch_related("sale_line").first()
                if not task or not task.sale_line:
                    continue
                line = task.sale_line
                # Through the shared billable seam: delivered quantity is what the customer
                # gets invoiced for, so time excluded from billing must not inflate it.
                sheets = await Timesheet.filter(Timesheet.billable_filter() & Q(task__id__eq=tid)).all()
                hours = sum(s.hours for s in sheets)
                # Convert ONLY when the line is actually sold in a unit of time. Conversion
                # divides by the unit's factor and rounds to its precision without regard to
                # category, so a service sold in Units turned 6.5 logged hours into 7
                # delivered — half an hour of billable work invented by a rounding step that
                # had no business running. A non-time unit is taken one-per-hour, which is
                # what selling a service "per unit" already means.
                await line.fetch_related("uom", "uom__category")
                qty = hours
                if line.uom and line.uom.category_id == time_category_id:
                    qty = line.uom.convert_from_base(hours)
                await SaleOrderLine.update([line], ctx={"delivery_sync": True}, qty_delivered=qty)
