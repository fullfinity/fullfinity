import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestProjectBilling(TestCase):
    """Invoice a project's billable timesheets."""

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
            prefix="PINV/",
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

        cls.service = await Product.create(name="IT Consulting", track_inventory=False)
        cls.service_variant = await ProductVariant.filter(product=cls.service.id).first()

        cls.customer = await Contact.create(name="PI Customer", is_customer=True)

    async def _billable_project(self):
        Project = get_model("Project")
        return await Project.create(
            name="Billable Engagement",
            company=self.company.id,
            contact=self.customer.id,
            billable=True,
            service_product=self.service_variant.id,
            timesheet_rate=100.0,
        )

    async def test_create_invoice_from_timesheets(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("ProjectTimesheet")
        FinancialDocument = get_model("FinancialDocument")

        project = await self._billable_project()
        task = await ProjectTask.create(name="Discovery", project=project.id)
        await ProjectTimesheet.create(task=task.id, hours=4.0)
        await ProjectTimesheet.create(task=task.id, hours=2.0)

        await project.action_create_invoice()

        invoices = (
            await FinancialDocument.filter(contact=self.customer.id, type="Customer Invoice")
            .prefetch_related("lines")
            .all()
        )
        self.assertEqual(len(invoices), 1)
        inv = invoices[0]
        # one line for the task: 6 hours x 100
        product_lines = [l for l in (inv.lines or []) if l.display_type == "Product"]
        self.assertEqual(len(product_lines), 1)
        self.assertAlmostEqual(product_lines[0].quantity, 6.0, places=2)
        self.assertAlmostEqual(product_lines[0].unit_price, 100.0, places=2)

    async def test_timesheets_not_double_billed(self):
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("ProjectTimesheet")

        project = await self._billable_project()
        task = await ProjectTask.create(name="Build", project=project.id)
        await ProjectTimesheet.create(task=task.id, hours=3.0)

        await project.action_create_invoice()
        # second run: nothing left to bill
        with self.assertRaises(UserError):
            await project.action_create_invoice()

    async def test_requires_service_product(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("ProjectTimesheet")

        project = await Project.create(
            name="No Product",
            company=self.company.id,
            contact=self.customer.id,
            billable=True,
            timesheet_rate=50.0,
        )
        task = await ProjectTask.create(name="X", project=project.id)
        await ProjectTimesheet.create(task=task.id, hours=1.0)
        with self.assertRaises(UserError):
            await project.action_create_invoice()

    async def test_profitability_revenue_vs_cost(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("ProjectTimesheet")

        project = await self._billable_project()
        await project.update(timesheet_cost_rate=40.0)
        task = await ProjectTask.create(name="Build", project=project.id)
        await ProjectTimesheet.create(task=task.id, hours=4.0)
        await ProjectTimesheet.create(task=task.id, hours=2.0)

        # Before invoicing: cost only (6h x 40 = 240), no revenue.
        project = await Project.filter(id=project.id).first()
        await project.compute_profitability()
        self.assertAlmostEqual(project.project_cost, 240.0, places=2)
        self.assertAlmostEqual(project.project_revenue, 0.0, places=2)
        self.assertAlmostEqual(project.project_margin, -240.0, places=2)

        # After invoicing 6h @ 100 → revenue 600, margin 360 (60%).
        await project.action_create_invoice()
        project = await Project.filter(id=project.id).first()
        await project.compute_profitability()
        self.assertAlmostEqual(project.project_revenue, 600.0, places=2)
        self.assertAlmostEqual(project.project_cost, 240.0, places=2)
        self.assertAlmostEqual(project.project_margin, 360.0, places=2)
        self.assertAlmostEqual(project.project_margin_percent, 60.0, places=1)
