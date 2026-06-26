from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.utils import round_float
from datetime import date
import logging

logger = logging.getLogger(__name__)


class PurchaseOrder(Model):
    _verbose_name = "Purchase Order"
    _name_field = "name"
    _collaborate = True
    _track = True
    _collaborate_contact = ["vendor"]
    _order_by = ["date DESC", "name DESC"]
    _global_search = True

    # Controlled edits when confirmed/locked
    _controlled_edits = {
        "exclusions": ["terms_conditions", "note", "state"],
        "condition": "Q(state__in=['Purchase Order', 'Done', 'Cancelled'])",
    }

    # === Identity Fields ===
    name = Char(
        max_length=50,
        description="Order Number",
        required=True,
        default="Draft",
        clone=False,
    )

    # === State Machine ===
    state = Selection(
        choices=["RFQ", "Sent", "Purchase Order", "Done", "Cancelled"],
        default="RFQ",
        description="Status",
        clone=False,
    )

    # === Dates ===
    date = Date(
        description="Order Date",
        required=True,
        default=lambda self: date.today(),
    )
    expected_date = Date(
        description="Expected Date",
        hint="Expected receipt date from vendor",
    )

    # === Vendor ===
    vendor = ManyToOne(
        "Contact",
        related_name="purchase_orders",
        required=True,
        description="Vendor",
        on_delete="RESTRICT",
    )
    vendor_reference = Char(
        max_length=255,
        description="Vendor Reference",
        hint="Vendor's reference or bill number",
    )
    agreement = ManyToOne(
        "PurchaseAgreement",
        related_name="orders",
        description="Blanket Agreement",
        on_delete="SET NULL",
        hint="The blanket/framework agreement this order was generated from.",
    )

    # === Pricing ===
    currency = ManyToOne(
        "Currency",
        related_name="purchase_orders",
        required=True,
        description="Currency",
        on_delete="RESTRICT",
    )

    # === Payment & Invoicing ===
    bill_policy = Selection(
        choices=["Ordered Quantities", "Received Quantities"],
        max_length=50,
        default="Ordered Quantities",
        description="Billing Policy",
        hint="Bill on ordered quantities or after receipt",
    )
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="purchase_orders",
        description="Payment Terms",
        on_delete="SET NULL",
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="purchase_orders",
        description="Tax Rule",
        on_delete="SET NULL",
    )

    # === Shipping ===
    incoterm = ManyToOne(
        "Incoterm",
        related_name="purchase_orders",
        description="Incoterm",
        on_delete="SET NULL",
    )

    # === Buyer ===
    user = ManyToOne(
        "User",
        related_name="purchase_orders",
        description="Buyer",
        on_delete="SET NULL",
    )

    # === Source Tracking ===
    origin = Char(
        max_length=255,
        description="Source Document",
        hint="Reference to originating document",
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="purchase_orders",
        required=True,
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )

    # === Lines ===
    lines = OneToMany(
        "PurchaseOrderLine",
        related_name="order",
        description="Order Lines",
    )

    # === Totals (Computed) ===
    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    total_tax = Monetary(
        description="Total Tax",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    total = Monetary(
        description="Total",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )

    # === Progress Tracking (Computed) ===
    bill_status = Selection(
        choices=["Nothing to Bill", "To Bill", "Fully Billed"],
        description="Bill Status",
        calculate="compute_bill_status",
        store=True,
        clone=False,
    )
    bills_count = Integer(
        description="Bills Count",
        calculate="compute_bills_count",
        store=False,
    )

    # === Content ===
    note = Text(description="Internal Notes")
    terms_conditions = Text(
        description="Terms & Conditions",
        hint="Displayed on printed purchase order",
    )

    # =========================================================================
    # CREATE OVERRIDE
    # =========================================================================

    async def create(cls, records):
        """Override create to generate sequence number and apply defaults."""
        env = env_ctx.get()
        Sequence = get_model("Sequence")
        Configuration = get_model("Configuration")

        for record in records:
            if not record.get("name") or record.get("name") == "Draft":
                record_date = record.get("date") or date.today()
                if isinstance(record_date, str):
                    record_date = date.fromisoformat(record_date)

                record["name"] = await Sequence.get_next("purchase_order_sequence", record_date)

            # Apply default billing policy from config
            if not record.get("bill_policy"):
                policy = await Configuration.get_config("purchase_bill_policy", env.default_company_id)
                if policy:
                    record["bill_policy"] = policy

            # Apply default terms & conditions from config
            if not record.get("terms_conditions"):
                terms = await Configuration.get_config("purchase_terms_conditions")
                if terms:
                    record["terms_conditions"] = terms

            # Auto-set currency from company if not provided
            if not record.get("currency"):
                Currency = get_model("Currency")
                if env.default_company_id:
                    Company = get_model("Company")
                    company = await Company.filter(id=env.default_company_id).first()
                    if company:
                        await company.fetch_related("currency")
                        if company.currency:
                            record["currency"] = company.currency.id
                if not record.get("currency"):
                    default_currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
                    if default_currency:
                        record["currency"] = default_currency.id

        return await super().create(records)

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("lines", "lines__subtotal", "lines__price_total", "lines__taxes")
    async def compute_totals(self):
        """Compute order totals from lines."""
        await self.fetch_related("lines", "currency")

        subtotal = 0.0
        total_tax = 0.0

        for line in self.lines or []:
            if line.display_type == "Product":
                line_subtotal = line.subtotal or 0.0
                subtotal += line_subtotal

                # Derive tax from line's already-computed price_total
                total_tax += (line.price_total or 0.0) - line_subtotal

        rounding = self.currency.rounding if self.currency else 0.01
        self.subtotal = round_float(subtotal, rounding=rounding)
        self.total_tax = round_float(total_tax, rounding=rounding)
        self.total = round_float(subtotal + total_tax, rounding=rounding)

    @Model.calculate("lines", "lines__qty_billed", "lines__quantity", "bill_policy", "state")
    async def compute_bill_status(self):
        """Compute bill status based on lines."""
        if self.state not in ["Purchase Order", "Done"]:
            self.bill_status = "Nothing to Bill"
            return

        await self.fetch_related("lines")

        total_to_bill = 0.0
        total_billed = 0.0

        for line in self.lines or []:
            if line.display_type != "Product":
                continue

            billable = await self._get_billable_qty(line)
            to_bill = billable - (line.qty_billed or 0.0)
            total_to_bill += max(0, to_bill)
            total_billed += line.qty_billed or 0.0

        if total_to_bill > 0:
            self.bill_status = "To Bill"
        elif total_billed > 0:
            self.bill_status = "Fully Billed"
        else:
            self.bill_status = "Nothing to Bill"

    async def _get_billable_qty(self, line):
        """Return the quantity of `line` that should be billable under the
        current `bill_policy`. Base purchase can only honor "Ordered
        Quantities"; purchase_inventory overrides this to honor "Received
        Quantities" using `line.qty_received`.
        """
        return line.quantity or 0.0

    @Model.calculate()
    async def compute_bills_count(self):
        """Count related vendor bills."""
        env = env_ctx.get()
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        await self.fetch_related("lines")
        line_ids = [line.id for line in self.lines or []]

        if not line_ids:
            self.bills_count = 0
            return

        bill_lines = (
            await FinancialDocumentLine.filter(purchase_lines__id__in=line_ids)
            .prefetch_related("financial_document")
            .all()
        )

        bill_ids = set()
        for bl in bill_lines:
            if bl.financial_document:
                bill_ids.add(bl.financial_document.id)

        self.bills_count = len(bill_ids)

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("vendor")
    async def on_vendor_change(self):
        """Auto-populate fields when vendor changes."""
        if not self.vendor:
            return

        await self.fetch_related("vendor", "vendor__tax_rule")
        env = env_ctx.get()

        # Set payment terms from vendor
        if self.vendor.vendor_payment_terms:
            self.payment_terms = self.vendor.vendor_payment_terms

        # Set currency from vendor
        if self.vendor.vendor_currency:
            self.currency = self.vendor.vendor_currency

        # Set tax rule from vendor or auto-detect
        if self.vendor.tax_rule:
            self.tax_rule = self.vendor.tax_rule
        else:
            TaxRule = get_model("TaxRule")
            fp = await TaxRule.get_tax_rule(self.vendor, self.company)
            if fp:
                self.tax_rule = fp

    @Model.ui_effect("company")
    async def on_company_change(self):
        """Update defaults when company changes."""
        if self.company:
            await self.fetch_related("company")
            if self.company.currency and not self.currency:
                self.currency = self.company.currency

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_send(self):
        """Send RFQ/PO to vendor via email."""
        if self.state not in ["RFQ", "Sent", "Purchase Order", "Done"]:
            raise UserError("Cannot send in current state.")

        # Mark an RFQ as Sent once it has been emailed to the vendor.
        if self.state == "RFQ":
            await self.update(state="Sent")

        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="purchase_order_send_template").first()

        await self.fetch_related("vendor")
        contacts = []
        if self.vendor:
            contacts.append(
                {
                    "id": self.vendor.id,
                    "name": self.vendor.name,
                    "email": self.vendor.email,
                }
            )

        return {
            "type": "send_message",
            "model": "PurchaseOrder",
            "record_id": self.id,
            "template_id": template.id if template else None,
            "contacts": contacts,
        }

    async def action_confirm(self):
        """Confirm the RFQ as a purchase order."""
        if self.state not in ["RFQ", "Sent"]:
            raise UserError("Only RFQs can be confirmed.")

        await self.fetch_related("lines")
        if not self.lines:
            raise UserError("Cannot confirm an order without lines.")

        await self.update(state="Purchase Order")

    async def action_cancel(self):
        """Cancel the order."""
        if self.state == "Done":
            raise UserError("Completed orders cannot be cancelled.")

        await self.update(state="Cancelled")

    async def action_reset_draft(self):
        """Reset cancelled order to draft."""
        if self.state != "Cancelled":
            raise UserError("Only cancelled orders can be reset to draft.")

        await self.update(state="RFQ")

    async def action_mark_done(self):
        """Mark order as done when all bills are complete."""
        if self.state != "Purchase Order":
            raise UserError("Only confirmed purchase orders can be marked as done.")

        if self.bill_status != "Fully Billed":
            raise UserError("Order has pending bills.")

        await self.update(state="Done")

    async def action_create_bill(self):
        """Open bill creation wizard."""
        if self.state != "Purchase Order":
            raise UserError("Only confirmed purchase orders can be billed.")

        if self.bill_status == "Fully Billed":
            raise UserError("This order is already fully billed.")

        return {
            "type": "wizard",
            "model": "CreateBillWizard",
            "title": "Create Bill",
            "ctx": {
                "active_id": self.id,
                "default_order": self.id,
            },
        }

    async def action_view_bills(self):
        """View related vendor bills."""
        await self.fetch_related("lines")

        env = env_ctx.get()
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        line_ids = [line.id for line in self.lines or []]
        if not line_ids:
            raise UserError("No order lines found.")

        bill_lines = (
            await FinancialDocumentLine.filter(purchase_lines__id__in=line_ids)
            .prefetch_related("financial_document")
            .all()
        )

        bill_ids = list(set(bl.financial_document.id for bl in bill_lines if bl.financial_document))

        if not bill_ids:
            raise UserError("No bills found for this order.")

        if len(bill_ids) == 1:
            return await get_action(
                model="FinancialDocument",
                record_id=bill_ids[0],
            )

        return await get_action(
            identifier="financial_document_vendor_bill_action",
            global_filter=f"Q(id__in={bill_ids})",
        )

    async def action_create_return(self):
        """Create a draft vendor return pre-filled from this order's product lines.
        Quantities default to the ordered amount — the user trims them to what is
        actually being returned, then confirms to issue a debit note."""
        if self.state not in ("Purchase Order", "Done"):
            raise UserError("Only confirmed purchase orders can be returned.")

        await self.fetch_related("lines", "vendor", "currency", "company")
        PurchaseReturn = get_model("PurchaseReturn")
        PurchaseReturnLine = get_model("PurchaseReturnLine")

        purchase_return = await PurchaseReturn.create(
            purchase_order=self,
            vendor=self.vendor,
            company=self.company,
            currency=self.currency,
        )

        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            await line.fetch_related("taxes")
            tax_ids = [["L", t.id] for t in (line.taxes or [])]
            await PurchaseReturnLine.create(
                purchase_return=purchase_return,
                purchase_order_line=line,
                product_variant=line.product_variant,
                description=line.description,
                quantity=line.quantity or 0.0,
                unit_price=line.unit_price or 0.0,
                taxes=tax_ids,
            )

        return await get_action(model="PurchaseReturn", record_id=purchase_return.id)

    async def action_vendor_confirm(self):
        """Portal action: Vendor confirms/accepts the RFQ."""
        if self.state not in ["RFQ", "Sent"]:
            raise UserError("Only RFQs can be confirmed.")

        await self.fetch_related("lines")
        if not self.lines:
            raise UserError("Cannot confirm an order without lines.")

        await self.update(state="Purchase Order")

        return {"type": "success", "message": "Order confirmed successfully."}
