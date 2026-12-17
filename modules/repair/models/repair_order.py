# SPDX-License-Identifier: Apache-2.0
from datetime import timedelta

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.utils import round_float


class RepairOrder(Model):
    """A repair job.

    Two shapes, chosen by ``repair_kind``:

    - **For Sold Product** — the item was sold through the system. ``product_variant``
      (+ optional ``lot`` serial and originating ``sale_order``) identifies it, giving
      full traceability back to the sale/delivery.
    - **Job Work** — a standalone repair of a customer-owned item that never lived in
      our catalogue. ``product_description`` names it in free text.

    Either way the mechanics are identical: spare **Part** lines are consumed from
    stock into the warehouse's Repairs location when the repair is finished, and any
    billable **Part**/**Labor** lines can be invoiced to the customer.
    """

    _verbose_name = "Repair Order"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "name")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope is stated rather than assumed.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "repair_order_sequence",
            "date": "schedule_date",
        },
    }
    _collaborate = True
    _track = True
    _order_by = ["schedule_date DESC", "name DESC"]
    _controlled_edits = [{
        "rows": True,
        "exclusions": ["state"],
        "condition": "Q(state__in=['Done', 'Cancelled'])",
    }]

    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The number is assigned in create(), so the
    # "Draft" placeholder is never what lands in the column.
    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        index=True,
    )
    state = Selection(
        choices=["Draft", "Confirmed", "Under Repair", "Repaired", "Done", "Cancelled"],
        default="Draft",
        description="Status",
        clone=False,
    )
    repair_kind = Selection(
        choices=["For Sold Product", "Job Work"],
        default="For Sold Product",
        description="Repair Type",
        hint=(
            "For Sold Product: repair an item sold through the system.\n"
            "Job Work: a standalone repair of a customer's own item."
        ),
    )
    priority = Selection(
        choices=["Low", "Normal", "High", "Urgent"],
        default="Normal",
        description="Priority",
    )

    # === Customer ===
    contact = ManyToOne(
        "Contact",
        related_name="repair_orders",
        required=True,
        description="Customer",
        on_delete="RESTRICT",
        # An order is raised for a customer, and for the company or person who
        # HOLDS the account — a child address is a delivery point, not a payer.
        filter="Q(is_customer=True) & Q(parent__isnull=True) & Q(entity_type__neq='Address')",
        # The originating sale's customer when one is named (see `compute_contact`).
        calculate="compute_contact",
        store=True,
        readonly=False,
    )
    invoice_address = ManyToOne(
        "Contact",
        related_name="repair_orders_invoice",
        description="Invoice Address",
        on_delete="SET NULL",
        filter="(Q(parent=contact) & (Q(is_billing=True) | Q(entity_type='Person'))) | Q(id=contact)",
        calculate="compute_invoice_address",
        store=True,
        readonly=False,
    )
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="repair_orders",
        description="Payment Terms",
        on_delete="SET NULL",
        calculate="compute_payment_terms",
        store=True,
        readonly=False,
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="repair_orders",
        description="Tax Rule",
        on_delete="SET NULL",
        calculate="compute_tax_rule",
        store=True,
        readonly=False,
    )

    # === What is being repaired ===
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="repair_orders",
        description="Product",
        on_delete="RESTRICT",
        hint="The item under repair (for a product sold through the system).",
        filter="Q(active=True)",
    )
    product = ManyToOne(
        "Product",
        related_name="repair_orders",
        description="Product",
        related_field="product_variant__product",
        store=False,
        on_delete="SET NULL",
    )
    lot = ManyToOne(
        "Lot",
        related_name="repair_orders",
        description="Lot/Serial",
        on_delete="SET NULL",
        hint="Serial or lot of the item being repaired.",
        filter="Q(product=product)",
    )
    sale_order = ManyToOne(
        "SaleOrder",
        related_name="repair_orders",
        description="Sale Order",
        on_delete="SET NULL",
        hint="The order this item was originally sold on, for traceability.",
        filter="Q(contact=contact)",
    )
    product_description = Char(
        max_length=255,
        description="Item to Repair",
        hint="Free-text description of the customer's item (job-work repairs).",
        calculate="compute_product_description",
        store=True,
        readonly=False,
    )
    complaint = Text(
        description="Reported Problem",
        hint="What the customer reports is wrong.",
    )

    # === Stock ===
    warehouse = ManyToOne(
        "Warehouse",
        related_name="repair_orders",
        required=True,
        description="Warehouse",
        on_delete="RESTRICT",
        default=lambda self: self._default_warehouse(),
    )
    source_location = ManyToOne(
        "Location",
        related_name="repair_orders_source",
        description="Parts Source Location",
        on_delete="RESTRICT",
        hint="Stock location spare parts are consumed from.",
        filter="Q(warehouse=warehouse) & Q(location_type='Storage')",
        calculate="compute_source_location",
        store=True,
        readonly=False,
    )

    # === Warranty / people ===
    under_warranty = Boolean(
        default=False,
        description="Under Warranty",
        hint="Covered by warranty — its part and labor lines are not billed unless you mark one billable.",
    )
    user = ManyToOne(
        "User",
        related_name="repair_orders",
        description="Technician",
        on_delete="SET NULL",
        default=lambda self: self._default_user(),
        filter="Q(groups__identifier='core_internal')",
    )
    tags = ManyToMany(
        "RepairTag",
        related_name="repair_orders",
        through="FkRepairOrderTag",
        description="Tags",
    )

    schedule_date = Datetime(
        description="Scheduled Date",
        default=lambda self: utc_now(),
    )
    date_repaired = Datetime(
        description="Repaired On",
        readonly=True,
        clone=False,
    )
    internal_notes = Text(description="Internal Notes")

    company = ManyToOne(
        "Company",
        related_name="repair_orders",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
        required=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="repair_orders",
        description="Currency",
        default=lambda self: self._default_currency(),
        on_delete="RESTRICT",
    )

    lines = OneToMany("RepairOrderLine", related_name="repair_order", description="Lines", clone=True)

    # === Totals ===
    untaxed_amount = Monetary(
        description="Untaxed Amount",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    tax_amount = Monetary(
        description="Taxes",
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

    invoice_status = Selection(
        choices=["Nothing to Invoice", "To Invoice", "Fully Invoiced", "No Charge"],
        default="Nothing to Invoice",
        description="Invoice Status",
        calculate="compute_invoice_status",
        track=True,
        store=True,
        clone=False,
    )
    invoices_count = Integer(
        description="Invoices",
        calculate="compute_invoices_count",
        store=False,
    )

    # =========================================================================
    # Defaults
    # =========================================================================
    async def _default_user(self):
        env = env_ctx.get()
        return env.user if env and env.user else None

    async def _default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    async def _default_warehouse(self):
        company = await get_user_company(self)
        if not company:
            return None
        # Prefer the configured repair warehouse, else the company's main warehouse.
        return await get_model("Warehouse").default_for(company.id, "repair_default_warehouse")

    # =========================================================================
    # Lifecycle
    # =========================================================================
    async def create(cls, records):
        # `repair_order.py`: numbering comes from `_numbering`.
        # Under Warranty is the caller's when given; otherwise the serial and the customer
        # decide it (`_derive_under_warranty`), so an order raised through the API or an
        # import is covered exactly as one typed into the form.
        warranty_given = [("under_warranty" in record) for record in records]
        result = await super().create(records)
        for order, given in zip(result, warranty_given):
            if not given:
                await order._derive_under_warranty(save=True)
        for order in result:
            if not order.currency_id:
                currency = await order._resolve_currency()
                if currency:
                    await order.update(currency=currency)
        return result

    async def _resolve_currency(self):
        """A currency, in order of preference: the order's own, its company's, then
        any configured currency (so a bare-bones company can't break Monetary/invoice
        rendering)."""
        if self.currency:
            return self.currency
        await self.fetch_related("company", "company__currency")
        if self.company and self.company.currency:
            return self.company.currency
        return await get_model("Currency").filter().order_by("id ASC").first()

    # =========================================================================
    # Computed fields
    # =========================================================================
    @Model.calculate("lines", "lines__subtotal", "lines__price_total", "lines__display_type", "currency")
    async def compute_totals(self):
        for record in self:
            rounding = 0.01
            if record.currency:
                rounding = record.currency.rounding or 0.01
            untaxed = 0.0
            total = 0.0
            for line in (record.lines or []):
                if line.display_type not in ("Part", "Labor"):
                    continue
                untaxed += line.subtotal
                total += line.price_total
            record.untaxed_amount = round_float(untaxed, rounding=rounding)
            record.total = round_float(total, rounding=rounding)
            record.tax_amount = round_float(total - untaxed, rounding=rounding)

    @Model.calculate(
        "state",
        "lines",
        "lines__billable",
        "lines__quantity",
        "lines__qty_invoiced",
        "lines__display_type",
    )
    async def compute_invoice_status(self):
        for record in self:
            billable = [
                l
                for l in (record.lines or [])
                if l.display_type in ("Part", "Labor") and l.billable
            ]
            if not billable:
                record.invoice_status = "No Charge"
                continue
            to_invoice = any(
                l.quantity - l.qty_invoiced > 0 for l in billable
            )
            if not to_invoice:
                record.invoice_status = "Fully Invoiced"
            elif record.state in ("Repaired", "Done"):
                record.invoice_status = "To Invoice"
            else:
                record.invoice_status = "Nothing to Invoice"

    @Model.calculate("lines", "lines__invoice_lines")
    async def compute_invoices_count(self):
        for record in self:
            if not record.id:
                record.invoices_count = 0
                continue
            doc_ids = set()
            for line in (record.lines or []):
                await line.fetch_related("invoice_lines")
                for inv_line in (line.invoice_lines or []):
                    doc_ids.add(inv_line.financial_document_id)
            record.invoices_count = len(doc_ids)

    # =========================================================================
    # Onchange
    # =========================================================================
    # The customer's terms. Editable computes (readonly=False): derived when an order is
    # made without them, kept when somebody sets them, derived again when the customer
    # (or, for the tax rule, the company) changes — on the form and every other path.

    @Model.calculate("sale_order")
    async def compute_contact(self):
        """The customer of the sale the item was sold on. The sale order is picked from the
        customer's own orders, so naming one names its customer too — on an order raised
        from the sale through the API as much as on the form. With no sale order the
        customer is whoever was chosen."""
        await self.fetch_related("sale_order", "contact")
        for record in self:
            sale = record.sale_order
            record.contact = sale.contact if sale and sale.contact_id else record.contact

    @Model.calculate("contact")
    async def compute_invoice_address(self):
        """Where the customer is billed — resolved by Contact itself (own address book
        first, the related company's second, the customer as the last resort), so a repair
        bills where every other document for this customer does."""
        await self.fetch_related("contact")
        for record in self:
            record.invoice_address = (
                (await record.contact.resolve_purpose_addresses())[0] if record.contact else None
            )

    @Model.calculate("product_variant")
    async def compute_product_description(self):
        """The item under repair, named after the product it was sold as. A job-work repair
        names no product, so its description is whatever was typed."""
        await self.fetch_related("product_variant")
        for record in self:
            variant = record.product_variant
            record.product_description = (
                variant.display_name if variant else record.product_description
            )

    @Model.calculate("warehouse")
    async def compute_source_location(self):
        """Parts come from the warehouse's own stock location unless somebody says
        otherwise."""
        await self.fetch_related("warehouse", "warehouse__location_stock")
        for record in self:
            record.source_location = record.warehouse.location_stock if record.warehouse else None

    @Model.calculate("contact", "company")
    async def compute_payment_terms(self):
        """The contact's terms, else the company default (PaymentTerm.for_contact)."""
        PaymentTerm = get_model("PaymentTerm")
        for record in self:
            record.payment_terms = await PaymentTerm.for_contact(
                record.contact, "Sale", record.company_id
            )

    @Model.calculate("contact", "company")
    async def compute_tax_rule(self):
        TaxRule = get_model("TaxRule")
        for record in self:
            record.tax_rule = (
                await TaxRule.get_tax_rule(record.contact, record.company) if record.contact else None
            )

    async def update(cls, records, **vals):
        """Every line follows the order's tax rule when it moves. The rule follows the
        customer as an editable compute, so it moves inside this update without being one
        of its vals: compare before and after, never test `in vals`."""
        if "under_warranty" in vals:
            await cls._refuse_warranty_change_once_billed(records, vals["under_warranty"])
        rule_before = {r.id: r.tax_rule_id for r in records}
        result = await super().update(records, **vals)
        TaxRule = get_model("TaxRule")
        for record in records:
            if record.tax_rule_id == rule_before.get(record.id):
                continue
            await record.fetch_related("lines", "tax_rule")
            await TaxRule.rederive_line_taxes(
                record.lines or [], "Sale", record.tax_rule,
                variant_of=lambda line: line.product_variant_id,
            )
        return result

    async def _refuse_warranty_change_once_billed(cls, records, under_warranty):
        """Changing the warranty re-derives every line's Billable flag, which would rewrite
        lines the customer has already been invoiced for. Credit the invoice first."""
        for record in records:
            if bool(record.under_warranty) == bool(under_warranty) or not record.id:
                continue
            if await record._open_invoice_ids():
                raise UserError(
                    "This repair has already been invoiced — cancel or credit the invoice "
                    "before changing its warranty."
                )

    async def _derive_under_warranty(self, save=False):
        """Whether the customer's serial is still under its warranty, today — asked of the
        lot (`Lot.covers`), which counts from the day this customer received it."""
        covered = False
        if self.lot_id and self.contact_id:
            lot = await get_model("Lot").filter(id=self.lot_id).first()
            if lot:
                covered = await lot.covers(self.contact_id, await company_today(self.company_id))
        if save:
            if covered and not self.under_warranty:
                await self.update(under_warranty=True)
        else:
            self.under_warranty = covered

    @Model.ui_effect("lot", "contact")
    async def on_lot_or_contact_change(self):
        """Picking the serial (or the customer) says whether it is still covered."""
        await self._derive_under_warranty()

    @Model.ui_effect("tax_rule")
    async def on_tax_rule_change(self):
        """Show every line under the new rule before it is saved (update() does the same
        for every other path — see TaxRule.line_taxes)."""
        await self.fetch_related("lines", "tax_rule")
        TaxRule = get_model("TaxRule")
        for line in self.lines or []:
            if not line.product_variant_id:
                continue
            line.taxes = await TaxRule.line_taxes(line.product_variant_id, "Sale", self.tax_rule)
        # The line amounts and the totals follow the new taxes on their own.

    # =========================================================================
    # Validation
    # =========================================================================
    @Model.validate("product_variant", "lot", "product_variant")
    async def validate_lot_matches_product(self):
        if not self.lot or not self.product_variant:
            return
        await self.fetch_related("lot", "product_variant", "product_variant__product")
        await self.lot.fetch_related("product")
        product = self.product_variant.product
        if self.lot.product and product and self.lot.product.id != product.id:
            raise UserError("The selected serial/lot does not belong to the product being repaired.")

    # =========================================================================
    # Actions
    # =========================================================================
    async def action_confirm(self):
        if self.state != "Draft":
            raise UserError("Only draft repair orders can be confirmed.")
        await self.fetch_related("lines")
        if self.repair_kind == "For Sold Product" and not self.product_variant:
            raise UserError("Choose the product being repaired, or switch this order to Job Work.")
        if self.repair_kind == "Job Work" and not (self.product_description or "").strip():
            raise UserError("Describe the item being repaired.")
        await self.update(state="Confirmed")

    async def action_start_repair(self):
        if self.state != "Confirmed":
            raise UserError("Only a confirmed repair order can be started.")
        await self.update(state="Under Repair")

    async def action_end_repair(self):
        """Finish the repair: consume/return spare parts through stock, then mark
        the order Repaired."""
        if self.state != "Under Repair":
            raise UserError("Only a repair that is under way can be finished.")
        # Consuming the parts is stock movement — warehouses, locations, transfers — which a
        # repair technician holds no rights to. It is the consequence of finishing a repair
        # they may finish, so it runs on the system's authority (unelevated, the warehouse
        # was unreadable and the move failed on "Field 'warehouse' not fetched").
        with elevate():
            await self._execute_part_moves()
        await self.update(state="Repaired", date_repaired=utc_now())

    async def action_done(self):
        if self.state != "Repaired":
            raise UserError("Only a repaired order can be closed.")
        await self.update(state="Done")

    async def action_cancel(self):
        if self.state in ("Done", "Cancelled"):
            raise UserError("This repair order can no longer be cancelled.")
        # Cancelling returns the parts to stock; with an invoice standing the customer would
        # still be billed for parts that are back on the shelf.
        if await self._open_invoice_ids():
            raise UserError("Cancel the invoice first — this repair has already been billed.")
        # Reverse any parts already moved so cancelling doesn't leave stock consumed — stock
        # movement, on the system's authority for the reason `action_end_repair` gives.
        with elevate():
            await self._reverse_part_moves()
        await self.update(state="Cancelled")

    async def action_reset_draft(self):
        if self.state != "Cancelled":
            raise UserError("Only a cancelled repair order can be reset to draft.")
        await self.update(state="Draft")

    async def action_create_invoice(self):
        """Bill the customer for billable parts and labor. Returns the new invoice."""
        if self.state not in ("Repaired", "Done"):
            raise UserError("Finish the repair before invoicing it.")
        if self.invoice_status == "No Charge":
            raise UserError("This repair has no billable lines.")
        if self.invoice_status == "Fully Invoiced":
            raise UserError("This repair is already fully invoiced.")

        with elevate():
            invoice = await self._create_invoice()
        if not invoice:
            if await self._open_invoice_ids():
                raise UserError(
                    "Everything billable is already on a draft invoice — open it from the "
                    "Invoices button and post it."
                )
            raise UserError("Nothing left to invoice on this repair.")
        # Recompute the stored status now that the links exist.
        await self.fetch_related("lines")
        return await open_created("FinancialDocument", invoice.id,
                                  t("Draft invoice created for {order}.", order=self.name))

    async def action_view_invoices(self):
        invoice_ids = await self._invoice_ids()
        if not invoice_ids:
            raise UserError("No invoices for this repair yet.")
        if len(invoice_ids) == 1:
            return await get_action(model="FinancialDocument", record_id=list(invoice_ids)[0])
        return await get_action(
            model="FinancialDocument",
            global_filter=Q(id__in=list(invoice_ids)),
            # These ids ARE the answer — see SaleOrder.action_view_invoices.
            replace_filter=True,
        )

    async def action_view_sale_order(self):
        if not self.sale_order:
            raise UserError("This repair is not linked to a sale order.")
        await self.fetch_related("sale_order")
        return await get_action(model="SaleOrder", record_id=self.sale_order.id)

    # =========================================================================
    # Stock movement
    # =========================================================================
    async def _resolve_locations(self):
        """Return (source_stock_location, repair_consumption_location)."""
        await self.fetch_related("warehouse", "source_location")
        warehouse = self.warehouse
        if not warehouse:
            raise UserError("Set a warehouse before moving parts.")
        source = self.source_location
        if not source:
            await warehouse.fetch_related("location_stock")
            source = warehouse.location_stock
        if not source:
            raise UserError("This warehouse has no stock location to consume parts from.")
        repair_loc = await warehouse.ensure_repair_location()
        if not repair_loc:
            raise UserError("Could not resolve the warehouse's Repairs location.")
        return source, repair_loc

    async def _execute_part_moves(self):
        """Move every not-yet-moved Part line. Add consumes stock→repairs; Remove
        salvages repairs→stock."""
        await self.fetch_related("lines")
        part_lines = [
            l for l in (self.lines or []) if l.display_type == "Part" and not l.move_done
        ]
        if not part_lines:
            return

        source, repair_loc = await self._resolve_locations()
        TransferMove = get_model("TransferMove")

        for line in part_lines:
            await line.fetch_related("product_variant", "uom", "lot")
            if not line.product_variant:
                continue
            qty = await line.get_qty_in_product_uom()
            if qty <= 0:
                continue

            # Whether stock may run short is the MOVE's question, answered by its own guard:
            # it honours the product's Allow Negative Stock and refuses to dip into stock
            # reserved for other documents. A check of our own here read one arbitrary quant
            # row (a second lot, a package) and ignored both, so it refused parts that were
            # on hand and allowed ones that were promised elsewhere.
            if line.operation == "Remove":
                move_source, move_dest = repair_loc, source
            else:
                move_source, move_dest = source, repair_loc

            move = await TransferMove.record(
                product_variant=line.product_variant,
                quantity=qty,
                source_location=move_source,
                dest_location=move_dest,
                move_type="Internal",
                lot=line.lot,
                origin=self.name,
            )
            await line.update(move_done=True, transfer_move=move)

    async def _reverse_part_moves(self):
        """Undo moved Add parts (return to stock) and moved Remove parts (re-consume)
        so a cancel restores stock to where it started."""
        await self.fetch_related("lines")
        moved = [l for l in (self.lines or []) if l.display_type == "Part" and l.move_done]
        if not moved:
            return
        source, repair_loc = await self._resolve_locations()
        TransferMove = get_model("TransferMove")
        for line in moved:
            await line.fetch_related("product_variant", "uom", "lot")
            qty = await line.get_qty_in_product_uom()
            if qty <= 0 or not line.product_variant:
                await line.update(move_done=False, transfer_move=None)
                continue
            # Reverse direction of the original move.
            if line.operation == "Remove":
                move_source, move_dest = source, repair_loc
            else:
                move_source, move_dest = repair_loc, source
            move = await TransferMove.record(
                product_variant=line.product_variant,
                quantity=qty,
                source_location=move_source,
                dest_location=move_dest,
                move_type="Internal",
                lot=line.lot,
                origin=f"{self.name} (reversal)",
            )
            await line.update(move_done=False, transfer_move=move)

    # =========================================================================
    # Invoicing internals
    # =========================================================================
    async def _open_invoice_ids(self):
        """Invoices for this repair that still count — drafts and posted ones, not those
        that were cancelled."""
        ids = await self._invoice_ids()
        if not ids:
            return set()
        docs = await get_model("FinancialDocument").filter(
            Q(id__in=list(ids)) & Q(state__neq="Cancelled")
        ).all()
        return {doc.id for doc in docs}

    async def _invoice_ids(self):
        doc_ids = set()
        await self.fetch_related("lines")
        for line in (self.lines or []):
            await line.fetch_related("invoice_lines")
            for inv_line in (line.invoice_lines or []):
                doc_ids.add(inv_line.financial_document_id)
        return doc_ids

    async def _create_invoice(self):
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        Journal = get_model("Journal")

        await self.fetch_related(
            "lines", "contact", "invoice_address", "company", "currency",
            "payment_terms", "tax_rule", "user",
        )

        journal = await Journal.resolve_default(self.company_id, "Sale")
        if not journal:
            raise UserError("No sales journal configured for this company.")

        currency = await self._resolve_currency()

        invoice_date = await company_today(self.company_id)
        due_date = invoice_date
        if self.payment_terms:
            await self.payment_terms.fetch_related("lines")
            if self.payment_terms.lines:
                max_days = max(pl.days for pl in self.payment_terms.lines)
                due_date = invoice_date + timedelta(days=max_days)

        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.contact,
            invoice_address=self.invoice_address or self.contact,
            company=self.company,
            currency=currency,
            journal=journal,
            date=invoice_date,
            due_date=due_date,
            payment_terms=self.payment_terms,
            tax_rule=self.tax_rule,
            reference=self.name,
            user=self.user,
        )

        seq = 10
        lines_created = 0
        for line in (self.lines or []):
            if line.display_type in ("Section", "Note"):
                # Only carry a section/note if it precedes a billed line; keep it
                # simple and skip standalone presentation lines on the invoice.
                continue
            if not line.billable:
                continue
            # Invoiced quantity counts POSTED invoices only, so a draft raised a moment ago is
            # not in it — subtract what is already waiting on one, or a second click bills
            # the same parts and labor twice.
            qty_to_invoice = line.quantity - line.qty_invoiced - await line.qty_on_draft_invoices()
            if qty_to_invoice <= 0:
                continue

            account = await self._get_income_account(line)
            await line.fetch_related("taxes")
            tax_ids = [["link", t.id] for t in (line.taxes or [])]

            inv_line = await FinancialDocumentLine.create(
                financial_document=invoice,
                product=line.product_variant,
                description=line.description or await self._line_label(line),
                quantity=qty_to_invoice,
                uom=line.uom_id,
                unit_price=line.unit_price,
                # The line's discount is part of its price: without it the invoice billed
                # the full amount while the repair showed the discounted total.
                discount=line.discount,
                account=account,
                taxes=tax_ids,
                sequence=seq,
            )
            await line.update(invoice_lines=[["link", inv_line.id]])
            lines_created += 1
            seq += 10

        if lines_created == 0:
            await invoice.delete()
            return None
        return invoice

    async def _line_label(self, line):
        if line.product_variant:
            return await line.product_variant.get_display_name()
        return "Labor" if line.display_type == "Labor" else "Part"

    async def _get_income_account(self, line):
        if line.product_variant:
            await line.fetch_related(
                "product_variant",
                "product_variant__product",
                "product_variant__product__category",
            )
            product = line.product_variant.product
            if product and product.category and product.category.income_account:
                return product.category.income_account

        # No category account -> resolve the default_income role (mapping → chart);
        # raises a clear "Key Accounts" error only if the chart has no income account.
        return await get_model("Account").resolve_role(
            "default_income", company_id=self.company_id
        )
