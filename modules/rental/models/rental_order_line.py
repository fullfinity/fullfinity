# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError, ValidationError

from ._conditions import RETURN_CONDITIONS


class FkRentalLineTax(Model):
    """Junction: RentalOrderLine ↔ Tax."""

    _verbose_name = "Rental Line Tax"

    rental_line = ManyToOne("RentalOrderLine", related_name="tax_links", required=True, on_delete="CASCADE")
    tax = ManyToOne("Tax", related_name="rental_line_links", required=True, on_delete="CASCADE")


class FkRentalLineInvoiceLine(Model):
    """Junction: RentalOrderLine ↔ FinancialDocumentLine — and, for a rental billed by the
    period, which billing period the invoice line charges (or credits) for.

    A periodic rental's bills are read back from these rows: what a period has been charged
    is the sum of its rows on invoices that still stand, so a deleted draft or a cancelled
    invoice simply leaves its period to be billed again. A row with no period is a
    whole-rental charge or a damage charge."""

    _verbose_name = "Rental Line Invoice Line Link"

    rental_line = ManyToOne("RentalOrderLine", related_name="invoice_line_links", required=True, on_delete="CASCADE")
    invoice_line = ManyToOne(
        "FinancialDocumentLine", related_name="rental_line_links", required=True, on_delete="CASCADE"
    )
    period_start = Datetime(description="Period Start")
    period_end = Datetime(description="Period End")


class RentalOrderLine(Model):
    _verbose_name = "Rental Order Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]
    # Rental charge & quantity lock once the goods are out; return quantity,
    # condition and damage stay editable so the return can be recorded, and invoicing
    # (which happens after pickup) still links its invoice lines and marks damage billed.
    _controlled_edits = [{
        "exclusions": [
            "qty_returned", "qty_lost", "return_condition", "damage_charge",
            "invoice_lines", "damage_invoiced",
        ],
        "condition": "Q(order__state__in=['Picked Up', 'Returned', 'Done', 'Cancelled'])",
    }]

    order = ManyToOne(
        "RentalOrder", related_name="lines", required=True, description="Rental Order", on_delete="CASCADE"
    )
    sequence = Integer(default=10, description="Sequence")

    display_type = Selection(
        choices=["Product", "Section", "Note"], default="Product", description="Line Type"
    )

    product_variant = ManyToOne(
        "ProductVariant", related_name="rental_order_lines", description="Product", on_delete="RESTRICT",
        filter="Q(product__is_rentable=True)",
    )
    # What picking a product decides — the text, unit, rate, deposit and taxes — is the
    # LINE's rule, so each is an editable stored compute (see "DERIVED FROM THE PRODUCT"
    # below): derived on every path a line is raised by (the form, an import, the API, an
    # assistant, a bridge), kept once somebody gives it, derived again when the product changes.
    description = Text(
        description="Description",
        required=True,
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    quantity = Float(description="Quantity", default=1.0, required=True, precision="uom__rounding", suffix_field="uom")
    uom = ManyToOne(
        "UoM",
        related_name="rental_order_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    # === Pricing (unit_price is the full-window rental price for ONE unit) ===
    unit_price = Monetary(
        description="Rental Price",
        required=True,
        currency_field="currency",
        hint="Price to rent one unit for the whole rental window.",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    discount = Float(description="Discount %", default=0.0)
    # Per-unit refundable deposit, snapshotted from the product when added.
    deposit_unit = Monetary(
        description="Deposit / Unit",
        currency_field="currency",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    taxes = ManyToMany(
        "Tax", through="FkRentalLineTax", related_name="rental_order_lines", description="Taxes",
        filter="Q(applies_on__in=['Sale', 'Both'])",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    subtotal = Monetary(description="Subtotal", calculate="compute_amounts", store=True, currency_field="currency")
    price_total = Monetary(description="Total", calculate="compute_amounts", store=True, currency_field="currency")

    # === Handover tracking — read from the line's movements (RentalMovement) ===
    movements = OneToMany("RentalMovement", related_name="rental_line", description="Movements")
    qty_picked_up = Float(
        description="Picked Up",
        default=0.0,
        calculate="compute_handover_quantities",
        store=True,
        clone=False,
        precision="uom__rounding",
        suffix_field="uom",
    )
    qty_returned = Float(
        description="Returned",
        default=0.0,
        calculate="compute_handover_quantities",
        store=True,
        clone=False,
        precision="uom__rounding",
        suffix_field="uom",
    )
    # Of what has been checked back in, the units that never came back. They are counted in
    # `qty_returned` too — the line is settled for them — but they are a disposal, not a
    # return: the fleet shrinks and the bridges take them off the books instead of restocking.
    qty_lost = Float(
        description="Lost",
        default=0.0,
        calculate="compute_handover_quantities",
        store=True,
        precision="uom__rounding",
        suffix_field="uom",
        clone=False,
        hint="Units recorded as lost on return. They leave the rental fleet for good.",
    )
    qty_out = Float(
        description="On Rent",
        default=0.0,
        calculate="compute_handover_quantities",
        store=True,
        clone=False,
        precision="uom__rounding",
        suffix_field="uom",
        hint="Units the customer has right now.",
    )
    rate_revisions = OneToMany("RentalRateRevision", related_name="rental_line", description="Rate Changes")
    return_condition = Selection(
        choices=RETURN_CONDITIONS,
        description="Condition",
        clone=False,
        hint="Condition of the goods on return.",
    )
    damage_charge = Monetary(
        default=0.0,
        description="Damage Charge",
        currency_field="currency",
        clone=False,
        hint="Charge for damage or loss, billed on the rental invoice.",
    )
    damage_invoiced = Boolean(default=False, description="Damage Invoiced", clone=False)

    # === Invoice tracking ===
    qty_invoiced = Float(description="Invoiced", default=0.0, calculate="compute_qty_invoiced", store=True, precision="uom__rounding", suffix_field="uom")
    invoice_lines = ManyToMany(
        "FinancialDocumentLine",
        through="FkRentalLineInvoiceLine",
        related_name="rental_lines",
        description="Invoice Lines",
        clone=False,
    )

    # === Related ===
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="rental_order_lines_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    currency = ManyToOne(
        "Currency",
        related_name="rental_order_lines_currency",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="rental_order_lines_company",
        description="Company",
        related_field="order__company",
        store=False,
        on_delete="SET NULL",
    )
    # Stored for reporting/pivot.
    order_state = Selection(
        choices=["Quote", "Sent", "Confirmed", "Picked Up", "Returned", "Done", "Cancelled"],
        description="Order Status",
        related_field="order__state",
    )
    order_contact = ManyToOne(
        "Contact",
        related_name="rental_order_lines_contact",
        description="Customer",
        related_field="order__contact",
        on_delete="SET NULL",
    )
    # Stored for the Rental Analysis report: a pivot groups by columns, not by a path.
    order_date = Date(
        description="Order Date",
        related_field="order__date",
    )
    order_user = ManyToOne(
        "User",
        related_name="rental_order_lines_user",
        description="Rental Agent",
        related_field="order__user",
        on_delete="SET NULL",
    )
    product_category = ManyToOne(
        "ProductCategory",
        related_name="rental_order_lines_category",
        description="Product Category",
        related_field="product_variant__product__category",
        on_delete="SET NULL",
    )

    # =========================================================================
    # COMPUTED
    # =========================================================================

    @Model.calculate("quantity", "unit_price", "discount", "taxes", "display_type", "order")
    async def compute_amounts(self):
        for record in self:
            if record.display_type != "Product":
                record.subtotal = 0.0
                record.price_total = 0.0
                continue
            await record.fetch_related("order__currency")
            amounts = await get_model("Tax").compute_line(
                record.taxes, record.quantity, record.unit_price, record.discount,
                currency=record.order.currency if record.order else None,
            )
            record.subtotal = amounts["subtotal"]
            record.price_total = amounts["total"]

    @Model.calculate("movements", "movements__kind", "movements__quantity")
    async def compute_handover_quantities(self):
        """Picked up, returned, lost and still out — sums over the line's movements, the one
        record of the handovers."""
        await self.fetch_related("movements")
        for record in self:
            picked = returned = lost = 0.0
            for move in record.movements or []:
                if move.kind == "Pickup":
                    picked += move.quantity
                elif move.kind == "Return":
                    returned += move.quantity
                else:
                    returned += move.quantity
                    lost += move.quantity
            record.qty_picked_up = picked
            record.qty_returned = returned
            record.qty_lost = lost
            record.qty_out = max(0.0, picked - returned)

    @Model.calculate(
        "invoice_lines",
        "invoice_lines__quantity",
        "invoice_lines__financial_document__state",
        "invoice_lines__financial_document__type",
    )
    async def compute_qty_invoiced(self):
        for record in self:
            total = 0.0
            for inv_line in record.invoice_lines or []:
                doc = inv_line.financial_document
                if not doc:
                    continue
                await inv_line.fetch_related("financial_document")
                if inv_line.financial_document.state != "Posted":
                    continue
                if inv_line.financial_document.type in ["Credit Note", "Debit Note"]:
                    total -= inv_line.quantity
                else:
                    total += inv_line.quantity
            record.qty_invoiced = total

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # Picking a product decides what the line says, its unit, its rate for the order's
    # window, its deposit and its taxes. That used to live in the form's product effect, with
    # a partial copy in `create` that re-derived a price or deposit given as 0 — so a line
    # deliberately rented free was charged anyway. Each value is the caller's once given;
    # only a change of product derives it again. (The window moving reprices through
    # `RentalOrder.update`, which honours `is_price_settled`.)

    @Model.calculate("product_variant", "order")
    async def compute_from_product(self):
        """The description, unit, rate, deposit and taxes the product gives the line.

        Both figures are the PRODUCT's, and both land on Monetary fields in the ORDER's
        currency — the deposit as much as the rate, since it is money the customer actually
        hands over and gets back. The rate is `rental_price_for` the order's window — the one
        answer the window's repricing gives too. A section or note keeps what it was given.
        """
        if not list(self):
            return
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "product_variant__product__sale_taxes",
            "product_variant__product__rental_pricings",
            "order",
            "order__currency",
            "order__tax_rule",
            "taxes",
        )
        TaxRule = get_model("TaxRule")
        for line in self:
            variant = line.product_variant
            product = variant.product if variant else None
            if not product:
                line.description = line.description
                line.uom = line.uom
                line.unit_price = line.unit_price
                line.deposit_unit = line.deposit_unit
                line.taxes = list(line.taxes or [])
                continue
            order = line.order
            line.description = variant.display_name
            line.uom = product.uom
            line.deposit_unit = await variant.price_in(
                product.rental_deposit,
                order.currency if order else None,
                company_id=order.company_id if order else None,
            )
            price = await line.rental_price_for(order.charge_hours if order else 0.0)
            line.unit_price = price if price is not None else line.unit_price
            line.taxes = await TaxRule.line_taxes(
                variant, "Sale", order.tax_rule if order else None
            )

    # =========================================================================
    # PRICING
    # =========================================================================

    def is_price_settled(self) -> bool:
        """Whether this line's financial terms are already fixed.

        Once any of it is invoiced the price is history — corrected by a credit note, not by
        an edit (on a rental billed by the period, by a dated rate change) — and a Done or
        Cancelled order is closed. Both read LOCAL fields, so this answers on an in-memory
        line as well as a persisted one.
        """
        return (self.qty_invoiced) > 0 or self.order_state in ("Done", "Cancelled")

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_swap(self):
        """Exchange units the customer has for others of the same item — a faulty one for a
        working one — without interrupting the rental."""
        await self.fetch_related("order")
        if self.order.state != "Picked Up" or self.qty_out <= 0:
            raise UserError(t("Only units the customer has can be swapped."))
        return {
            "type": "wizard",
            "model": "RentalSwapWizard",
            "title": t("Swap Units"),
            "ctx": {"active_id": self.id, "default_rental_line": self.id},
        }

    async def action_change_rate(self):
        """Change the rate of a line billed by the period, from a given moment on."""
        await self.fetch_related("order")
        if not self.order.is_periodic:
            raise UserError(t("Only a rental billed by the period can change its rate while it runs."))
        if self.order.state not in ("Confirmed", "Picked Up"):
            raise UserError(t("The rate can be changed only while the rental runs."))
        return {
            "type": "wizard",
            "model": "RentalRateWizard",
            "title": t("Change Rate"),
            "ctx": {"active_id": self.id, "default_rental_line": self.id},
        }

    async def rental_price_for(self, duration_hours):
        """This line's unit price for a window of `duration_hours`, in the order's currency.

        Returns the figure rather than writing it, so a caller that has to PERSIST it does not
        assign first: a value already on the record and then handed to `update()` has not
        moved, so the write recomputes nothing and tells no dependant — the line lands its new
        price while the order total goes on counting the old one.
        """
        if self.display_type != "Product" or not self.product_variant:
            return None
        await self.fetch_related(
            "order", "order__currency", "product_variant", "product_variant__product"
        )
        product = self.product_variant.product
        if not product:
            return None
        rate = await product.get_rental_price(duration_hours or 0.0)
        return await self.product_variant.price_in(
            rate,
            self.order.currency if self.order else None,
            company_id=self.order.company_id if self.order else None,
        )

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("product_variant")
    async def on_product_change(self):
        """Clearing the product clears its derivation, deposit included — a line still
        quoting the old item's rate and deposit is what the customer signs. (Picking a
        product derives the line through `compute_from_product`, on every path.)"""
        if self.product_variant:
            return
        self.description = ""
        self.uom = None
        self.unit_price = 0.0
        self.deposit_unit = 0.0
        self.taxes = []

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("product_variant", "display_type")
    def validate_product_required(self):
        if self.display_type == "Product" and not self.product_variant:
            raise ValidationError("Product is required.")

    @Model.validate("quantity")
    def validate_quantity(self):
        if self.display_type == "Product" and (self.quantity) <= 0:
            raise ValidationError("Quantity must be greater than zero.")

    @Model.validate("discount")
    def validate_discount(self):
        if self.discount and (self.discount < 0 or self.discount > 100):
            raise ValidationError("Discount must be between 0 and 100.")

    @Model.validate("product_variant", "display_type")
    async def validate_rentable(self):
        """Only rentable products belong on a rental line."""
        if self.display_type != "Product" or not self.product_variant:
            return
        await self.fetch_related("product_variant", "product_variant__product")
        product = self.product_variant.product
        if product and not product.is_rentable:
            raise ValidationError(
                t("'{name}' is not marked as rentable. Enable 'Can be Rented' on the product.", name=product.name)
            )
