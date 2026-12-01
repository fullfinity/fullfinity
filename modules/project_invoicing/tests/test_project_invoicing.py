# SPDX-License-Identifier: Apache-2.0
"""Sales-order-driven project billing.

Confirming an order with a timesheet-tracked service line creates a project +
task, logged billable hours become the line's delivered quantity, and the order
invoices that delivered time at the line's (pricelist) price.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module project_invoicing
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.utils import serialize


class TestProjectBilling(TestCase):
    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")

        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name="PI Test Co", currency=cls.usd.id)

        cls.income_account = await Account.create(
            name="Service Revenue - PI",
            code=f"4-PI-{str(uuid.uuid4())[:6]}",
            type="Income",
        )
        cls.receivable_account = await Account.create(
            name="AR - PI",
            code=f"12-PI-{str(uuid.uuid4())[:6]}",
            type="Receivable",
            reconcile=True,
        )
        seq = await Sequence.create(
            identifier=f"pi_inv_{str(uuid.uuid4())[:8]}",
            prefix="PINV-",
            size=4,
            next_number=1,
        )
        cls.sale_journal = await Journal.create(
            name="Sales - PI",
            type="Sale",
            default_account=cls.receivable_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

        cls.pricelist = await Pricelist.filter(active=True).first()
        if not cls.pricelist:
            cls.pricelist = await Pricelist.create(name="Default PI", currency=cls.usd.id)

        # Service billed by logged time → a task in a fresh project per order.
        cls.service = await Product.create(
            name="Consulting",
            track_inventory=False,
            service_tracking="Create Task in New Project",
        )
        cls.service_variant = await ProductVariant.filter(product=cls.service.id).first()

        cls.customer = await Contact.create(name="PI Customer", is_customer=True)

    async def _confirmed_service_order(self, unit_price=150.0, quantity=10.0, invoice_policy="Delivered Quantities"):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer.id,
            company=self.company.id,
            pricelist=self.pricelist.id,
            currency=self.usd.id,
            invoice_policy=invoice_policy,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=self.service_variant.id,
            description="Consulting hours",
            quantity=quantity,
            unit_price=unit_price,
        )
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()
        line = await SaleOrderLine.filter(id=line.id).first()
        return order, line

    async def test_confirm_creates_project_and_task(self):
        order, line = await self._confirmed_service_order()
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")

        project = await Project.filter(sale_order=order.id).first()
        self.assertIsNotNone(project, "a project should be created from the order")

        task = await ProjectTask.filter(sale_line=line.id).first()
        self.assertIsNotNone(task, "a task should be linked to the service line")
        self.assertEqual(task.project_id, project.id)

        # The line is now timesheet-delivered.
        self.assertEqual(line.delivery_source, "Timesheets")

    async def test_service_line_added_after_confirmation_gets_its_task(self):
        """Work sold after confirmation still reaches someone's board.

        Task creation runs inside action_confirm, so a line added later had no task and
        no project — while its delivered quantity still expected to come from logged
        time, which nobody could log.
        """
        SaleOrderLine = get_model("SaleOrderLine")
        ProjectTask = get_model("ProjectTask")

        order, _line = await self._confirmed_service_order()

        added = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=self.service_variant.id,
            description="Extra consulting hours",
            quantity=4.0,
            unit_price=150.0,
        )
        added_line = added[0]

        task = await ProjectTask.filter(sale_line=added_line.id).first()
        self.assertIsNotNone(task, "a line added after confirmation must get its task")
        added_line = await SaleOrderLine.filter(id=added_line.id).first()
        self.assertEqual(added_line.delivery_source, "Timesheets")

    async def test_confirm_is_idempotent(self):
        """A line already linked to a task is not duplicated."""
        order, line = await self._confirmed_service_order()
        ProjectTask = get_model("ProjectTask")
        # Re-run the creation hook directly.
        await order._create_project_tasks()
        tasks = await ProjectTask.filter(sale_line=line.id).all()
        self.assertEqual(len(tasks), 1)

    async def _log(self, task_id, hours, approve=True, **kw):
        """Log time and — when the approval gate is installed (the full-install context where
        timesheet_approval is co-installed) — approve it, so the hours are billable. In
        project_invoicing's own isolation there is no gate, so the conditional is a no-op and
        the tests stay valid in both. Non-billable time stays excluded via is_billable.

        Pass ``approve=False`` for time a test needs to keep editable — approved time is frozen
        by the approval module's controlled-edits rule."""
        Timesheet = get_model("Timesheet")
        kw.setdefault("company", self.company.id)
        ts = (await Timesheet.create(task=task_id, hours=hours, **kw))[0]
        if approve and "approval_state" in Timesheet._fields:
            await ts.update(approval_state="Approved")
        return ts

    async def _reopen(self, ts):
        """Reopen approved time for editing — the real flow after reversing its invoice. No-op
        without the approval gate."""
        Timesheet = get_model("Timesheet")
        if "approval_state" in Timesheet._fields:
            await ts.update(approval_state="Draft")

    async def test_billable_hours_become_delivered(self):
        order, line = await self._confirmed_service_order()
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")
        SaleOrderLine = get_model("SaleOrderLine")

        task = await ProjectTask.filter(sale_line=line.id).first()
        await self._log(task.id, 4.0)
        await self._log(task.id, 2.5)
        # Non-billable time must not roll into delivered.
        await self._log(task.id, 3.0, is_billable=False)

        line = await SaleOrderLine.filter(id=line.id).first()
        self.assertAlmostEqual(line.qty_delivered, 6.5, places=2)

    async def test_logging_more_than_ordered_flags_over_delivered(self):
        order, line = await self._confirmed_service_order(quantity=2.0)
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")
        SaleOrderLine = get_model("SaleOrderLine")

        task = await ProjectTask.filter(sale_line=line.id).first()
        await self._log(task.id, 5.0)

        line = await SaleOrderLine.filter(id=line.id).first()
        self.assertAlmostEqual(line.qty_delivered, 5.0, places=2)
        self.assertTrue(line.over_delivered)

    async def test_manual_delivered_blocked_on_timesheet_line(self):
        order, line = await self._confirmed_service_order()
        SaleOrderLine = get_model("SaleOrderLine")
        with self.assertRaises(UserError):
            await line.update(qty_delivered=99.0)

    async def test_invoice_bills_delivered_hours_at_line_price(self):
        """Even under an 'Ordered' order policy, the timesheet line bills delivered."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")
        SaleOrderLine = get_model("SaleOrderLine")

        order, line = await self._confirmed_service_order(
            unit_price=150.0, quantity=10.0, invoice_policy="Ordered Quantities"
        )
        task = await ProjectTask.filter(sale_line=line.id).first()
        await self._log(task.id, 6.0)

        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()

        line = await SaleOrderLine.filter(id=line.id).prefetch_related("invoice_lines").first()
        product_lines = list(line.invoice_lines or [])
        self.assertEqual(len(product_lines), 1)
        # 6 delivered hours billed (not the 10 ordered), at the line price.
        self.assertAlmostEqual(product_lines[0].quantity, 6.0, places=2)
        self.assertAlmostEqual(product_lines[0].unit_price, 150.0, places=2)

    async def test_existing_project_mode_requires_default_project(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        product = await Product.create(
            name="Retainer",
            track_inventory=False,
            service_tracking="Create Task in Existing Project",
        )
        variant = await ProductVariant.filter(product=product.id).first()
        order = await SaleOrder.create(
            contact=self.customer.id,
            company=self.company.id,
            pricelist=self.pricelist.id,
            currency=self.usd.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Retainer",
            quantity=1.0,
            unit_price=100.0,
        )
        with self.assertRaises(UserError):
            await order.action_confirm()

    async def test_cancel_uninvoiced_keeps_project_and_time(self):
        """Cancelling an un-invoiced order is allowed and preserves the work record."""
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")
        SaleOrder = get_model("SaleOrder")

        order, line = await self._confirmed_service_order()
        task = await ProjectTask.filter(sale_line=line.id).first()
        ts = await self._log(task.id, 3.0)

        order = await SaleOrder.filter(id=order.id).first()
        await order.action_cancel()

        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.state, "Cancelled")
        # The project, task and logged time survive — they record real work/cost.
        self.assertIsNotNone(await Project.filter(sale_order=order.id).first())
        self.assertIsNotNone(await ProjectTask.filter(id=task.id).first())
        self.assertIsNotNone(await ProjectTimesheet.filter(id=ts.id).first())

    async def test_cancel_blocked_after_invoicing(self):
        """Once an order is invoiced it can't be cancelled — credit note instead."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        FinancialDocument = get_model("FinancialDocument")

        order, line = await self._confirmed_service_order(unit_price=100.0, quantity=10.0)
        task = await ProjectTask.filter(sale_line=line.id).first()
        await self._log(task.id, 5.0)

        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        line = await SaleOrderLine.filter(id=line.id).prefetch_related("invoice_lines").first()
        invoice = await FinancialDocument.filter(id=(list(line.invoice_lines or [])[0]).financial_document_id).first()
        await invoice.post()

        order = await SaleOrder.filter(id=order.id).first()
        with self.assertRaises(UserError):
            await order.action_cancel()

    async def test_cancel_blocked_after_down_payment(self):
        """A posted down-payment (advance) also blocks cancellation, though it isn't line-linked."""
        Account = get_model("Account")
        CompanyConfig = get_model("CompanyConfig")
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        SaleOrder = get_model("SaleOrder")
        FinancialDocument = get_model("FinancialDocument")

        dp_acct = await Account.create(
            name="Down Payments - PI",
            code=f"23-PI-{str(uuid.uuid4())[:6]}",
            type="Current Liability",
        )
        await get_model("AccountRoleMapping").set_account(
            "customer_down_payments", dp_acct.id, self.company.id
        )

        order, line = await self._confirmed_service_order(unit_price=100.0, quantity=10.0)
        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Down Payment (Fixed)", "down_payment_amount": 200.0}
        )
        await wizard.action_create_invoice()

        order = await SaleOrder.filter(id=order.id).prefetch_related("down_payments", "down_payments__invoice").first()
        dp_inv = await FinancialDocument.filter(id=order.down_payments[0].invoice_id).first()
        await dp_inv.post()

        order = await SaleOrder.filter(id=order.id).first()
        with self.assertRaises(UserError):
            await order.action_cancel()

    async def test_profitability_from_sale_order(self):
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")

        order, line = await self._confirmed_service_order(unit_price=100.0, quantity=10.0)
        project = await Project.filter(sale_order=order.id).first()
        await project.update(timesheet_cost_rate=40.0)
        task = await ProjectTask.filter(sale_line=line.id).first()
        await self._log(task.id, 6.0)

        # Before invoicing: cost only (6h × 40 = 240), no revenue yet.
        project = await Project.filter(id=project.id).first()
        await project.compute_profitability()
        self.assertAlmostEqual(project.project_cost, 240.0, places=2)
        self.assertAlmostEqual(project.project_revenue, 0.0, places=2)

        # After invoicing 6 delivered hours @ 100 → revenue 600, margin 360 (60%).
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        # Revenue counts posted invoices only (qty_invoiced).
        line = await get_model("SaleOrderLine").filter(id=line.id).prefetch_related("invoice_lines").first()
        invoice = (list(line.invoice_lines or [])[0]).financial_document_id
        invoice = await get_model("FinancialDocument").filter(id=invoice).first()
        await invoice.post()

        project = await Project.filter(id=project.id).first()
        await project.compute_profitability()
        self.assertAlmostEqual(project.project_revenue, 600.0, places=2)
        self.assertAlmostEqual(project.project_cost, 240.0, places=2)
        self.assertAlmostEqual(project.project_margin, 360.0, places=2)
        self.assertAlmostEqual(project.project_margin_percent, 60.0, places=1)

    # ── Billed time is frozen (invoice_project_billing) ──────────────────────

    async def _invoice_and_post(self, order, line):
        """Bill the order's delivered time and post the invoice; return the posted invoice."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")
        SaleOrderLine = get_model("SaleOrderLine")
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        line = await SaleOrderLine.filter(id=line.id).prefetch_related("invoice_lines").first()
        inv_id = (list(line.invoice_lines or [])[0]).financial_document_id
        invoice = await FinancialDocument.filter(id=inv_id).first()
        await invoice.post()
        return invoice

    async def test_project_billed_time_freezes_once_invoiced(self):
        """Fully-invoiced delivered time is linked to the invoice → frozen against edit/delete."""
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")

        order, line = await self._confirmed_service_order(unit_price=150.0, quantity=10.0)
        task = await ProjectTask.filter(sale_line=line.id).first()
        ts = await self._log(task.id, 6.0)

        await self._invoice_and_post(order, line)
        ts = await ProjectTimesheet.filter(id=ts.id).bypass_cache().first()
        self.assertTrue(ts.invoiced, "billed delivered time should be linked to its invoice line")

        async with self.act_as_role("timesheet_manager_group", "projects_manager_group"):
            type(self).env.active_company_ids = [self.company.id]
            with self.assertRaises(UserError):
                await ts.update(hours=99.0)
            with self.assertRaises(UserError):
                await ts.delete()

        ts = await ProjectTimesheet.filter(id=ts.id).bypass_cache().first()
        self.assertEqual(ts.hours, 6.0, "the billed hours must be untouched")

    async def test_partial_billing_leaves_new_time_editable(self):
        """Only the fully-billed portion freezes — time logged after stays editable."""
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")

        order, line = await self._confirmed_service_order(unit_price=150.0, quantity=20.0)
        task = await ProjectTask.filter(sale_line=line.id).first()
        billed = await self._log(task.id, 6.0)
        await self._invoice_and_post(order, line)  # delivered 6 == invoiced 6 → billed freezes

        # More time logged after invoicing: the line is now partially billed (9 delivered, 6
        # invoiced), so this fresh entry is never linked and remains editable. Left unapproved
        # so it isn't frozen by the approval gate — it's exactly the editable-time case.
        fresh = await self._log(task.id, 3.0, approve=False)

        billed = await ProjectTimesheet.filter(id=billed.id).bypass_cache().first()
        fresh = await ProjectTimesheet.filter(id=fresh.id).bypass_cache().first()
        self.assertTrue(billed.invoiced)
        self.assertFalse(fresh.invoiced)

        async with self.act_as_role("timesheet_manager_group", "projects_manager_group"):
            type(self).env.active_company_ids = [self.company.id]
            await fresh.update(hours=4.0)  # editable
            with self.assertRaises(UserError):
                await billed.update(hours=99.0)  # frozen

        fresh = await ProjectTimesheet.filter(id=fresh.id).bypass_cache().first()
        self.assertEqual(fresh.hours, 4.0)

    async def test_credit_note_reopens_billed_time(self):
        """Reversing the invoice with a credit note unfreezes the time it billed."""
        FinancialDocument = get_model("FinancialDocument")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")

        order, line = await self._confirmed_service_order(unit_price=150.0, quantity=10.0)
        task = await ProjectTask.filter(sale_line=line.id).first()
        ts = await self._log(task.id, 6.0)
        invoice = await self._invoice_and_post(order, line)
        self.assertTrue((await ProjectTimesheet.filter(id=ts.id).bypass_cache().first()).invoiced)

        await invoice.action_create_reversal()
        credit = await FinancialDocument.filter(
            type="Credit Note", source_document=invoice.number
        ).first()
        await credit.post()

        ts = await ProjectTimesheet.filter(id=ts.id).bypass_cache().first()
        self.assertFalse(ts.invoiced, "credit note should unlink the reversed time")
        # Reversing the invoice lifts the billing freeze; with the approval gate present the
        # time is also reopened for editing (the real "credit, then reopen" flow).
        await self._reopen(ts)
        async with self.act_as_role("timesheet_manager_group", "projects_manager_group"):
            type(self).env.active_company_ids = [self.company.id]
            await ts.update(hours=7.0)  # editable again
        ts = await ProjectTimesheet.filter(id=ts.id).bypass_cache().first()
        self.assertEqual(ts.hours, 7.0)


class TestProfitabilityIsManagerOnly(TestCase):
    """A project's cost, revenue and margin are not for everyone who can see the project.

    Projects carries an involvement record rule, so any member of the team can read a project
    they are on. These five figures shipped ungated on it, which meant a contractor on one
    task could read the company's internal cost per hour and the project's margin. They are
    gated with `Field(groups=...)` rather than a `groups:` on the view node, because the node
    gate is client-side — the arch element is hidden while the values still travel in the
    record payload. This asserts the values are actually withheld, not merely not drawn.

    All five, not the two that look sensitive: margin is revenue minus cost, so gating any
    subset hands the rest back by subtraction.
    """

    GATED = [
        "timesheet_cost_rate",
        "project_cost",
        "project_revenue",
        "project_margin",
        "project_margin_percent",
    ]

    async def _payload_as(self, *groups):
        Project = get_model("Project")
        async with self.act_as_role(*groups):
            record = await Project.filter(id=self.project_id).first()
            self.assertIsNotNone(record, f"{groups} cannot read the project at all")
            payload = await serialize([record], self.GATED + ["id", "name"])
        return payload[0] if isinstance(payload, list) else payload

    async def setUp(self):
        await super().setUp()
        Project = get_model("Project")
        # A MEMBER of the project, not a stranger: the involvement record rule already hides
        # a project from someone who is not on it, and a test that leans on that proves
        # nothing about the field gate. The person this protects against is the one who can
        # legitimately open the project — a contractor on one task — and must still not read
        # what the company pays per hour.
        member = await self.role_user("projects_user_group")
        project = await Project.create(
            name=f"Margin Gate {uuid.uuid4().hex[:6]}",
            members=[["link", [member.id]]],
        )
        self.project_id = project[0].id

    async def test_a_team_member_cannot_read_the_figures(self):
        payload = await self._payload_as("projects_user_group")
        self.assertEqual(payload.get("name") is not None, True, "the member does read the project")
        for name in self.GATED:
            self.assertNotIn(
                name,
                payload,
                f"'{name}' reached a team member — Field(groups=...) is the gate that withholds "
                f"the VALUE; a groups: on the view node only hides the widget client-side.",
            )

    async def test_a_project_manager_reads_them(self):
        """The other half: the gate must not lock out the people it is for."""
        payload = await self._payload_as("projects_manager_group")
        for name in self.GATED:
            self.assertIn(name, payload, f"'{name}' is withheld from a project manager")


class TestOrderLinksToItsWork(TestProjectBilling):
    """The order opens the project and tasks it created. The link only ran the other way:
    a project had a Sales Order button, and the order pointed at nothing — and an "Existing
    Project" line's task lived in a project not linked to the order at all."""

    async def test_a_new_project_order_counts_its_project_and_task(self):
        order, line = await self._confirmed_service_order()
        self.assertEqual(order.project_count, 1)
        self.assertEqual(order.project_task_count, 1)
        project = await get_model("Project").filter(sale_order=order.id).first()
        result = await order.action_view_projects()
        self.assertEqual(result["record_id"], project.id)
        task = await get_model("ProjectTask").filter(sale_line=line.id).first()
        result = await order.action_view_project_tasks()
        self.assertEqual(result["record_id"], task.id)

    async def test_an_existing_project_lines_project_is_counted_through_its_task(self):
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        board = (await get_model("Project").create(name="Retainers", company=self.company.id))[0]
        product = await Product.create(
            name="Retainer Hours", track_inventory=False,
            service_tracking="Create Task in Existing Project", service_default_project=board.id,
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        order = await SaleOrder.create(
            contact=self.customer.id, company=self.company.id,
            pricelist=self.pricelist.id, currency=self.usd.id,
        )
        for description in ("Retainer A", "Retainer B"):
            await get_model("SaleOrderLine").create(
                order=order.id, display_type="Product", product_variant=variant.id,
                description=description, quantity=1.0, unit_price=100.0,
            )
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.project_count, 1)
        self.assertEqual(order.project_task_count, 2)
        self.assertEqual(await order._project_ids(), [board.id])

    async def test_an_order_with_no_service_work_shows_nothing(self):
        order = await get_model("SaleOrder").create(
            contact=self.customer.id, company=self.company.id,
            pricelist=self.pricelist.id, currency=self.usd.id,
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.project_count, 0)
        self.assertEqual(order.project_task_count, 0)
