# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import ValidationError
from datetime import date


class FkPurchaseLineTax(Model):
    """Junction table for PurchaseOrderLine to Tax many-to-many relationship."""

    _verbose_name = "Purchase Line Tax"

    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="tax_links",
        required=True,
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="purchase_line_links",
        required=True,
        on_delete="CASCADE",
    )


class FkPurchaseLineNoVariantValue(Model):
    """Junction: a purchase line's chosen 'Never'-mode attribute values.

    These do not define a variant — they ride on the line and tell the vendor what to make
    or fit (a sport cap, an engraving). A buyer needs them per QUANTITY, which is why the
    matrix treats them as axes rather than a footnote: twenty standard lids and ten sport
    caps are two lines, not one line with a note.
    """

    _verbose_name = "Purchase Line Option"

    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="no_variant_value_links",
        required=True,
        on_delete="CASCADE",
    )
    value = ManyToOne(
        "ProductAttributeValue",
        related_name="purchase_line_no_variant_links",
        required=True,
        on_delete="CASCADE",
    )


class FkPurchaseLineBillLine(Model):
    """Junction table for linking purchase lines to vendor bill lines."""

    _verbose_name = "Purchase Line Bill Line Link"

    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="bill_line_links",
        required=True,
        on_delete="CASCADE",
    )
    bill_line = ManyToOne(
        "FinancialDocumentLine",
        related_name="purchase_line_links",
        required=True,
        on_delete="CASCADE",
    )


# `price_terms` looks the vendor entry up itself unless the caller already did — None is a
# real answer (the vendor has no entry), so "not looked up" needs its own marker.
_LOOKUP = object()


class PurchaseOrderLine(Model):
    _verbose_name = "Purchase Order Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]

    # === Parent Reference ===
    order = ManyToOne(
        "PurchaseOrder",
        related_name="lines",
        required=True,
        description="Purchase Order",
        on_delete="CASCADE",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )

    # === Line Type ===
    display_type = Selection(
        choices=["Product", "Section", "Note"],
        default="Product",
        description="Line Type",
    )

    # === Product ===
    # WHAT THE BUYER PICKS. A variant is a combination — a shirt in five sizes and four
    # colours is twenty of them, named almost identically — so a picker over variants asks
    # the buyer to find one row in a cartesian product, and buying a run of sizes means
    # finding twenty of them. They pick the product; how many of each combination is
    # answered by the matrix, or by there being only one.
    product = ManyToOne(
        "Product",
        related_name="purchase_order_lines",
        description="Product",
        on_delete="RESTRICT",
        filter="Q(purchase_allowed=True)",
        # The variant's own template, however the variant was set — see
        # `compute_from_product`. Still pickable on its own: a product with several
        # variants is picked first and its combination asked for after.
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # Whether this line's product still has combinations to choose between. A mirror of the
    # product's own stored flag, because a VIEW has to be able to ask: the client's Q
    # evaluator cannot walk a relation, so a rule that needs this reads it off the line.
    is_configurable = Boolean(
        related_field="product__configurable",
        store=False,
        description="Configurable",
    )
    # Whether WHAT THIS LINE BUYS is settled — the one answer to "may the product (or its
    # combination) still change?". Read by the product/variant pickers' `readonly` (and so
    # by the picker's Edit Configuration action, drawn only while the picker is editable)
    # and by `_guard_product_edit`, which refuses the write.
    product_locked = Boolean(
        calculate="compute_product_locked",
        store=False,
        description="Product Locked",
    )
    # WHAT THE LINE IS. Resolved from the product plus the chosen combination, never typed:
    # receipts, valuation and bills all key on the variant, so it stays the line's real
    # product reference — it is just no longer the field authored by hand.
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="purchase_order_lines",
        description="Variant",
        on_delete="RESTRICT",
        filter="Q(purchase_allowed=True)",
    )
    description = Text(
        description="Description",
        required=True,
        calculate="compute_description",
        store=True,
        readonly=False,
    )

    # === Options the matrix chose that the variant does not carry ===
    # 'Never'-mode attribute values: they are part of what the vendor is being asked for,
    # but not part of variant identity, so they live on the line. Without these a buyer
    # could pick a colour and nothing else — the lid and the engraving were unaskable.
    no_variant_values = ManyToMany(
        "ProductAttributeValue",
        through="FkPurchaseLineNoVariantValue",
        related_name="purchase_order_lines_no_variant",
        description="Options",
    )
    # Free text typed for an is_custom value, keyed by attribute-value id.
    #
    # No `option_price_extra` counterpart to the sale line's: `price_extra` is what an
    # option adds to what we CHARGE. What we PAY is the vendor's price for the goods, which
    # arrives from the vendor entry or the cost — adding a sales surcharge to a purchase
    # cost would invent a number no vendor quoted.
    custom_values = JSON(default={}, description="Custom Values")

    # === Quantities ===
    quantity = Float(
        description="Quantity",
        default=1.0,
        required=True,
        precision="uom__rounding",
        suffix_field="uom",
    )
    uom = ManyToOne(
        "UoM",
        related_name="purchase_order_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    # === Quantity Tracking ===
    qty_billed = Float(
        description="Billed",
        default=0.0,
        calculate="compute_qty_billed",
        store=True,
        precision="uom__rounding",
        suffix_field="uom",
    )
    qty_to_bill = Float(
        description="To Bill",
        calculate="compute_qty_to_bill",
        store=True,
        precision="uom__rounding",
        suffix_field="uom",
    )
    # The billing (and, with inventory, receipt) progress behind the line's
    # fulfillment indicator, rendered in a popover by the SummaryIndicator widget —
    # the same one the sales order grid uses. One quiet icon column in place of
    # number columns: the tint says how far along the line is, the popover carries
    # the quantities. Null until the order is confirmed and on section/note lines
    # (so the icon hides). Non-stored — it moves with every bill. Shape is the
    # widget's generic payload:
    #   {status, color, uom, rows: [{label, value} | {divider, label}, …]}
    # The inventory bridge redeclares this field to put receipts on the headline
    # and billing second (see PurchaseOrderLineInventory); both read the billing
    # axis from `_billing_progress`, so the wording lives once.
    fulfillment_summary = JSON(
        calculate="compute_fulfillment_summary",
        store=False,
        description="Fulfillment Summary",
        hint="Billed / to bill breakdown for this line.",
    )

    # === Pricing ===
    unit_price = Monetary(
        description="Unit Price",
        required=True,
        currency_field="currency",
        calculate="compute_unit_price",
        store=True,
        readonly=False,
    )
    discount = Float(
        description="Discount %",
        default=0.0,
    )
    # The blanket-agreement item this line draws down. It is what the agreement's Ordered
    # quantity counts, and what priced the line. RESTRICT: an agreed item cannot vanish from
    # under the orders that called it off.
    agreement_line = ManyToOne(
        "PurchaseAgreementLine",
        related_name="order_lines",
        description="Agreement Item",
        on_delete="RESTRICT",
        hint="The blanket agreement item this line is ordered against, at its agreed price.",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    # === Taxes ===
    taxes = ManyToMany(
        "Tax",
        through="FkPurchaseLineTax",
        related_name="purchase_order_lines",
        description="Taxes",
        filter="Q(applies_on='Purchase') | Q(applies_on='Both')",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    # === Computed Totals ===
    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_amounts",
        store=True,
        currency_field="currency",
    )
    price_total = Monetary(
        description="Total",
        calculate="compute_amounts",
        store=True,
        currency_field="currency",
    )

    # === Related Fields ===
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="purchase_order_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    currency = ManyToOne(
        "Currency",
        related_name="purchase_order_lines_currency",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="purchase_order_lines_company",
        description="Company",
        related_field="order__company",
        store=False,
        on_delete="SET NULL",
    )

    # === Report Related Fields (stored for pivot/reporting) ===
    order_vendor = ManyToOne(
        "Contact",
        related_name="purchase_order_lines_vendor",
        description="Vendor",
        related_field="order__vendor",
        on_delete="SET NULL",
    )
    order_date = Date(
        description="Order Date",
        related_field="order__date",
    )
    order_state = Selection(
        choices=["RFQ", "Sent", "Purchase Order", "Done", "Cancelled"],
        description="Order Status",
        related_field="order__state",
    )
    order_user = ManyToOne(
        "User",
        related_name="purchase_order_lines_user",
        description="Buyer",
        related_field="order__user",
        on_delete="SET NULL",
    )
    product_category = ManyToOne(
        "ProductCategory",
        related_name="purchase_order_lines_category",
        description="Product Category",
        related_field="product_variant__product__category",
        on_delete="SET NULL",
    )

    # === Bill Tracking ===
    bill_lines = ManyToMany(
        "FinancialDocumentLine",
        through="FkPurchaseLineBillLine",
        related_name="purchase_lines",
        description="Bill Lines",
        clone=False,
    )

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # Picking a product decides what the line says, in which unit, under which agreement,
    # with which taxes and at what price. That is the LINE's rule, so it lives here and
    # holds on every path — the form, an import, the API, an assistant. It used to live in
    # the form's product effect, with a partial copy in `create`: a line created anywhere
    # else was refused for want of a description, or stored at a price of 0 and carried
    # through receipt and bill at 0. Each value is the caller's once given (editable
    # computes), and only a change of product (or, for the price, of unit) derives it again.

    @Model.calculate("product_variant", "display_type", "order")
    async def compute_from_product(self):
        TaxRule = get_model("TaxRule")
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "product_variant__product__purchase_taxes",
            "order",
            "order__vendor",
            "order__tax_rule",
        )
        lines = list(self)
        if not lines:
            return
        entries = await self._page_vendor_entries(lines)
        under_agreement = await self._vendors_under_agreement(lines)
        for line, page_entry in zip(lines, entries):
            variant = line.product_variant
            if line.display_type != "Product" or not variant:
                # A section or note has no product, and a product line without one is
                # measured and taxed by nothing. Its PRODUCT stands: a product with several
                # variants is picked before its combination is.
                line.product = line.product if line.display_type == "Product" else None
                line.uom = None
                line.agreement_line = None
                line.taxes = []
                continue

            product = variant.product
            line.product = product if product else line.product
            # A blanket agreement with this vendor for this product outranks the price
            # list, and the line orders in the agreed item's unit.
            terms = (
                await line.agreement_terms(line.order, variant)
                if line.order and line.order.vendor_id in under_agreement
                else None
            )
            line.agreement_line = terms["agreement_line"] if terms else None
            vendor_entry = page_entry if not terms else None
            if terms:
                line.uom = terms["uom"]
            elif vendor_entry and vendor_entry.vendor_uom:
                line.uom = vendor_entry.vendor_uom
            else:
                line.uom = product.uom if product else None
            line.taxes = await TaxRule.line_taxes(
                variant, "Purchase", line.order.tax_rule if line.order else None
            )

    @Model.calculate("product_variant", "no_variant_values", "custom_values", "display_type", "order")
    async def compute_description(self):
        """What the vendor reads — the product, and the options the line carries with it.

        Its own compute because it answers to the OPTIONS as well as the product: changing
        the engraving rewrites the text the vendor is sent, but must not reset a unit or
        taxes somebody chose.
        """
        await self.fetch_related(
            "product_variant", "product_variant__product", "order", "order__vendor",
            "no_variant_values",
        )
        lines = list(self)
        if not lines:
            return
        entries = await self._page_vendor_entries(lines)
        for line, vendor_entry in zip(lines, entries):
            variant = line.product_variant
            if line.display_type != "Product":
                line.description = line.description   # a section or note says what was typed
                continue
            if not variant:
                line.description = ""
                continue
            line.description = await line.compose_description(
                variant,
                vendor_entry,
                no_variant_values=[v.id for v in (line.no_variant_values or [])],
                custom_values=line.custom_values,
            )

    @Model.calculate("product_variant", "uom", "order")
    async def compute_unit_price(self):
        # Not `uom` or `agreement_line`: they are this page's own derived values, just
        # worked out by `compute_from_product`; `price_terms` reads them as they stand.
        await self.fetch_related(
            "product_variant", "product_variant__product", "product_variant__product__uom",
            "order", "order__vendor",
        )
        lines = list(self)
        if not lines:
            return
        entries = await self._page_vendor_entries(lines)
        under_agreement = await self._vendors_under_agreement(lines)
        for line, entry in zip(lines, entries):
            if not line.is_vendor_priced():
                line.unit_price = 0.0
                continue
            line.unit_price = (
                await line.price_terms(
                    entry=entry,
                    agreements=bool(line.order) and line.order.vendor_id in under_agreement,
                )
            )["unit_price"]

    async def _page_vendor_entries(cls, lines) -> list:
        """Each line's vendor price-list entry — for the whole page in ONE query, aligned with
        `lines`. Expects the page to have `product_variant`, `order` loaded."""
        return await get_model("ProductVendor").best_entries([
            {
                "product": line.product_variant.product_id,
                "product_variant": line.product_variant_id,
                "vendor": line.order.vendor_id,
                "quantity": line.quantity or 1.0,
                "as_of_date": line._order_date(),
            }
            if line.display_type == "Product" and line.product_variant and line.order
            and line.order.vendor_id
            else None
            for line in lines
        ])

    async def _vendors_under_agreement(cls, lines) -> set:
        """The vendors on these lines' orders with any confirmed blanket agreement — one
        query, so a page whose vendors have none (nearly every page) asks per line nothing."""
        vendor_ids = sorted({
            line.order.vendor_id for line in lines if line.order and line.order.vendor_id
        })
        if not vendor_ids:
            return set()
        agreements = await get_model("PurchaseAgreement").filter(
            Q(state="Confirmed") & Q(vendor__in=vendor_ids)
        ).all()
        return {agreement.vendor_id for agreement in agreements}

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("qty_billed", "order_state")
    async def compute_product_locked(self):
        """Locked once the line is committed to a product:

        * billed — what the vendor billed was this product;
        * on a Done or Cancelled order — closed;
        * SAVED on a placed order — placing it planned the receipt for this product in
          this combination, and swapping it underneath would have the warehouse expect
          the old one. A line added after the order is placed stays open until it is
          saved, so a buyer can still pick and configure it.

        A line that is not saved has no positive id — that is how an unsaved grid row
        (hydrated for a ui-effect) answers "open".
        """
        for record in self:
            saved = isinstance(record.id, int) and record.id > 0
            record.product_locked = bool(
                record.qty_billed > 0
                or record.order_state in ("Done", "Cancelled")
                or (record.order_state == "Purchase Order" and saved)
            )

    @Model.calculate("quantity", "unit_price", "discount", "taxes", "display_type", "order")
    async def compute_amounts(self):
        """Compute line subtotal and total including taxes."""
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

    @Model.calculate(
        "bill_lines",
        "bill_lines__quantity",
        "bill_lines__financial_document__state",
        "bill_lines__financial_document__type",
    )
    async def compute_qty_billed(self):
        """Compute billed quantity from vendor bill lines."""
        for record in self:

            total_billed = 0.0
            for bill_line in record.bill_lines or []:
                if bill_line.financial_document:
                    await bill_line.fetch_related("financial_document")
                    if bill_line.financial_document.state == "Posted":
                        if bill_line.financial_document.type in ["Credit Note", "Debit Note"]:
                            total_billed -= bill_line.quantity
                        else:
                            total_billed += bill_line.quantity

            record.qty_billed = total_billed

    async def bill_policy(self):
        """The billing basis for this line, resolved most-specific-first.

        1. The **product's** own policy, when it states one (anything but
           "Follow the Purchase Order"). The product's nature decides the basis
           regardless of what the order was set to — a licence bills ordered,
           goods matched to their receipt bill received.
        2. Otherwise, the **order's** policy — itself defaulted from the
           company's Purchase setting, and required, so there is always one.
        """
        await self.fetch_related("product_variant", "product_variant__product")
        product = self.product_variant.product if self.product_variant else None
        product_policy = product.bill_policy if product else None
        if product_policy and product_policy != "Follow the Purchase Order":
            return product_policy
        await self.fetch_related("order")
        return self.order.bill_policy

    async def billable_qty(self):
        """The quantity of this line that can be billed under its resolved policy.

        Base purchase knows only what was ordered, so this is the ordered quantity
        whatever the policy says; the inventory bridge overrides it to answer
        "Received Quantities" from the receipt ledger. The one seam every reader
        of "how much may the vendor bill" goes through — the line's `qty_to_bill`,
        the order's bill status and the Create Bill wizard — so they cannot
        disagree about the basis.
        """
        return self.quantity

    @Model.calculate(
        "quantity",
        "qty_billed",
        "order__bill_policy",
        "product_variant__product__bill_policy",
    )
    async def compute_qty_to_bill(self):
        """Compute quantity remaining to bill on the line's resolved basis."""
        for record in self:
            qty_to_bill = (await record.billable_qty()) - record.qty_billed
            record.qty_to_bill = max(0.0, qty_to_bill)

    def _shows_fulfillment(self):
        """Whether this line has fulfillment to report at all: a product line on an
        order the vendor has been sent, i.e. one that can be received and billed."""
        return self.display_type == "Product" and self.order_state in ("Purchase Order", "Done")

    def _billing_progress(self):
        """The billing axis of the fulfillment indicator: ``(status, rows)``.

        Shared by the base indicator (billing is its headline) and the inventory
        bridge's (billing is the secondary line under receipts), so the three
        billing states are worded in one place.
        """
        billed = self.qty_billed
        to_bill = self.qty_to_bill
        if billed <= 1e-9:
            status = "Not Billed"
        elif to_bill > 1e-9:
            status = "Partially Billed"
        else:
            status = "Billed"
        rows = [
            {"label": "Billed", "value": round(billed, 2)},
            {"label": "To bill", "value": round(to_bill, 2)},
        ]
        return status, rows

    @Model.calculate("quantity", "qty_billed", "qty_to_bill", "display_type", "uom", "order_state")
    async def compute_fulfillment_summary(self):
        """Per-line billing progress, as one indicator payload.

        Without inventory a purchase line has a single axis — how much of it the
        vendor has billed — so that is the headline and the colour: grey until a
        bill posts, orange while part of the quantity is still to bill, green once
        it is fully billed. Blank on RFQs and on section/note lines so the column
        stays quiet where it means nothing.
        """
        for record in self:
            record.fulfillment_summary = record._billing_summary() if record._shows_fulfillment() else None

    def _billing_summary(self):
        """The billing-only indicator payload — the whole indicator here, and the one the
        inventory bridge falls back to for a line nothing is received against (a service, a
        product that does not track inventory, a description-only line). Expects `uom` fetched.
        """
        status, rows = self._billing_progress()
        color = {"Not Billed": "gray", "Partially Billed": "orange"}.get(status, "green")
        return {
            "status": status,
            "color": color,
            "uom": self.uom.name if self.uom else None,
            "rows": [{"label": "Ordered", "value": round(self.quantity, 2)}, *rows],
        }

    async def _returnable_basis(self):
        """Everything this line ever had to give back — used to explain *why* nothing is
        returnable (never received/billed vs. already sent back). `returnable_remaining`
        is what callers should ask for.

        The ledgers net a return out as it completes, so the current figure alone can't
        tell "we never received these" from "we received them and sent them all back" —
        both read 0. Adding back what live returns took reconstructs the gross figure, so
        the two cases stay distinguishable.

        Base purchase has no stock, so the basis is what the vendor billed us. The
        purchase_inventory bridge widens it to max(received, billed) so
        received-but-unbilled stock can still be sent back.
        """
        await self.fetch_related("return_lines", "return_lines__purchase_return")
        returned = sum(rl.quantity for rl in self._live_return_lines())
        return max([0.0, *(basis + returned for basis, _pending in await self._returnable_ledgers())])

    async def returnable_remaining(self, exclude_return_id=None):
        """Units of this line that can still go back to the vendor.

        Each ledger the return touches already *nets the return out itself*: a posted
        debit note subtracts from `qty_billed`, and (with inventory) a shipped return
        transfer subtracts from `qty_received`. So only the returns those figures have
        NOT yet absorbed are deducted here — subtracting every live return on top of a
        ledger that already netted it counted the same return twice and made goods still
        physically in the warehouse unreturnable.

        `exclude_return_id` leaves one return out, so a return being confirmed doesn't
        count its own quantity against itself.
        """
        return max(
            [0.0, *(basis - pending for basis, pending in await self._returnable_ledgers(exclude_return_id))]
        )

    async def _returnable_ledgers(self, exclude_return_id=None):
        """One `(basis, pending)` pair per ledger a vendor return can draw on: what that
        ledger says we hold, and how much of it live returns have claimed but the ledger
        has not absorbed yet. Base purchase bills but doesn't stock, so there is one
        ledger; the inventory bridge adds the received one."""
        return [(self.qty_billed, await self._pending_debit_returns(exclude_return_id))]

    def _live_return_lines(self, exclude_return_id=None):
        """This line's return lines that still hold quantity (Draft or Done, not
        cancelled). Assumes `return_lines`/`return_lines__purchase_return` are fetched."""
        return [
            rl
            for rl in (self.return_lines or [])
            if rl.purchase_return
            and rl.purchase_return.state in ("Draft", "Done")
            and rl.purchase_return.id != exclude_return_id
        ]

    async def _pending_debit_returns(self, exclude_return_id=None):
        """Live return quantity not yet reflected in `qty_billed`. A return's debit note
        lands on posting, and posting is part of confirming the return, so a return with
        a posted debit note is already netted out of the billed figure."""
        # Whether the return has settled is read off its debit note (Invoicing), which the
        # person returning may not be able to read; skipped silently, it would then
        # raise "not fetched". A quantity is computed from it, nothing is shown.
        with elevate():
            await self.fetch_related(
                "return_lines", "return_lines__purchase_return", "return_lines__purchase_return__debit_note"
            )
        pending = 0.0
        for rl in self._live_return_lines(exclude_return_id):
            debit_note = rl.purchase_return.debit_note
            if debit_note and debit_note.state == "Posted":
                continue
            pending += rl.quantity
        return pending

    # =========================================================================
    # PRICING HELPERS
    # =========================================================================

    def is_vendor_priced(self) -> bool:
        """Whether the vendor's own price list is what sets this line's unit price.

        A Section or Note carries no price, and a line with no product has nothing to look
        up — neither is re-sourced when the order changes vendor.
        """
        return self.display_type == "Product" and bool(self.product_variant)

    def is_price_settled(self) -> bool:
        """Whether this line's financial terms are already fixed.

        Once any of it is billed the price is history — it is corrected by a debit note, not
        by an edit — and a Done or Cancelled order is closed. Both read LOCAL fields, so this
        answers on an in-memory line as well as a persisted one.
        """
        return (self.qty_billed) > 0 or self.order_state in ("Done", "Cancelled")

    async def agreement_terms(cls, order, variant, uom=None, agreement_line=None, vendor=None):
        """What a blanket agreement says this purchase costs, or None when none applies.

        `{"agreement_line", "unit_price", "uom"}` — the agreed price per `uom` (the agreed
        item's own unit when None) in `order`'s currency. Every route that prices a purchase
        line asks this FIRST and falls back to the vendor's price list only on None: picking
        the product, changing the vendor, replenishment, dropship, a requisition. An agreed
        price that only one of them honoured would make what a product costs depend on which
        screen happened to raise the order.

        `vendor` overrides the order's (a vendor switch prices against the incoming one).
        `agreement_line` skips the lookup — the caller already knows which item is drawn.
        An order already drawn against an agreement looks only inside that one.
        """
        if not variant:
            return None
        await order.fetch_related("vendor", "currency", "agreement")
        vendor = vendor or order.vendor
        if not vendor:
            return None
        order_date = order.date
        if isinstance(order_date, str):
            order_date = date.fromisoformat(order_date[:10])

        if agreement_line is None:
            # An order is drawn against one agreement; once it is, a vendor switch has
            # already dropped it (PurchaseOrder.update), so it only ever narrows to a
            # contract with this same vendor.
            agreement = order.agreement
            if agreement and agreement.vendor_id != (vendor if isinstance(vendor, int) else vendor.id):
                agreement = None
            agreement_line = await get_model("PurchaseAgreementLine").find_applicable(
                vendor=vendor,
                variant=variant,
                as_of_date=order_date,
                company=order.company_id,
                agreement=agreement,
            )
            if not agreement_line:
                return None

        await agreement_line.fetch_related("product_variant", "product_variant__uom")
        line_uom = uom or agreement_line.product_variant.uom
        unit_price = await agreement_line.unit_price_in(
            line_uom, order.currency, company_id=order.company_id, as_of_date=order_date
        )
        return {"agreement_line": agreement_line, "unit_price": unit_price, "uom": line_uom}

    async def vendor_price_for(self, vendor, as_of_date=None):
        """This line's unit price under `vendor`, in the order's currency.

        The same answer picking the product gives (`price_terms`), so switching an order's
        vendor lands on exactly the price picking the product again for that vendor would —
        an agreed price when the incoming vendor has an agreement for it.
        """
        terms = await self.vendor_terms_for(vendor, as_of_date)
        return terms["unit_price"] if terms else None

    async def vendor_terms_for(self, vendor, as_of_date=None):
        """`{"unit_price", "agreement_line"}` for this line under `vendor`, or None.

        `agreement_line` is None when the price came from the vendor's price list; a caller
        applying the result writes both, so a line that stops being covered by an agreement
        stops counting against it.
        """
        if not vendor or not self.is_vendor_priced():
            return None
        terms = await self.price_terms(vendor=vendor, as_of_date=as_of_date)
        return {"unit_price": terms["unit_price"], "agreement_line": terms["agreement_line"]}

    async def price_terms(self, vendor=None, as_of_date=None, entry=_LOOKUP, agreements=True):
        """What this line costs — THE answer, wherever the line is priced from.

        `{"unit_price", "agreement_line", "source"}`, the price per the LINE's unit in the
        order's currency: an agreement with the vendor first, else the vendor's price list
        for this quantity, else the product's cost. `source` says which ("Agreement",
        "Vendor", "Cost"). Picking the product, changing its unit or quantity, and switching
        the order's vendor all ask this, so a product costs the same whichever screen raised
        the line — the vendor switch used to skip the unit conversion the unit change did.

        `vendor` overrides the order's (a vendor switch prices against the incoming one);
        the order's own agreement item is then not assumed to carry over. `entry` and
        `agreements` are what a page already looked up for this line (`compute_unit_price`):
        its vendor entry, and whether its vendor has any agreement to look in.
        """
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "uom",
            "order",
            "order__vendor",
            "agreement_line",
        )
        variant = self.product_variant
        product = variant.product if variant else None
        if not variant or not product:
            return {"unit_price": 0.0, "agreement_line": None, "source": "Cost"}
        order = self.order
        switching = vendor is not None
        vendor = vendor or (order.vendor if order else None)

        if order and vendor and agreements:
            terms = await self.agreement_terms(
                order,
                variant,
                uom=self.uom,
                agreement_line=None if switching else self.agreement_line,
                vendor=vendor,
            )
            if terms:
                return {
                    "unit_price": terms["unit_price"],
                    "agreement_line": terms["agreement_line"],
                    "source": "Agreement",
                }

        price, currency, price_uom, source = None, None, product.uom, "Cost"
        if entry is _LOOKUP:
            entry = await self._vendor_entry(vendor, as_of_date) if vendor else None
        if entry:
            await entry.fetch_related("currency", "vendor_uom")
            price, currency, source = entry.price, entry.currency, "Vendor"
            price_uom = entry.vendor_uom or product.uom
        if price is None:
            # Cost is held per the product's own unit, in company currency.
            price = (await variant.get_cost_price()) or 0.0
        if price_uom and self.uom and self.uom.id != price_uom.id:
            price = price * ((self.uom.factor or 1.0) / (price_uom.factor or 1.0))
        return {
            "unit_price": await self._to_order_currency(price, currency),
            "agreement_line": None,
            "source": source,
        }

    async def _vendor_entry(self, vendor, as_of_date=None):
        """The vendor's price-list entry for this line's product and quantity, at the order
        date — or None."""
        variant = self.product_variant
        return await get_model("ProductVendor").get_best_vendor(
            product=variant.product,
            vendor=vendor,
            quantity=self.quantity or 1.0,
            as_of_date=as_of_date or self._order_date(),
            product_variant=variant,
        )

    def _order_date(self):
        order_date = self.order.date if self.order else None
        if isinstance(order_date, str):
            order_date = date.fromisoformat(order_date[:10])
        return order_date

    async def _to_order_currency(self, price, source_currency):
        """Convert a source price into the order's currency at the order-date rate.

        `source_currency` is the Currency the price is expressed in; when None the
        price is assumed to be in the company (base) currency — that's the case for
        a cost-price fallback. Returns the price unchanged when there's nothing to
        convert (no price, no order/company currency, or already same currency).
        """
        if not price:
            return price

        await self.fetch_related(
            "order", "order__currency", "order__company", "order__company__currency"
        )
        order = self.order
        if not order or not order.currency or not order.company:
            return price

        company = order.company
        from_currency = source_currency or company.currency
        if not from_currency or from_currency.id == order.currency.id:
            return price

        CurrencyRate = get_model("CurrencyRate")
        return await CurrencyRate.convert(
            price, from_currency.id, order.currency.id, company.id, order.date
        )

    async def compose_description(
        cls, variant, vendor_entry=None, no_variant_values=None, custom_values=None
    ):
        """The text a purchase line carries for `variant`, ordered or procured.

        The line always OPENS with what the product is — `[SKU] Name (attributes)` — and a
        second line names it the way the counterparty does. Our own purchase description
        wins; failing that, the vendor's name for the goods, when a vendor entry is known.
        The identity used to be replaced outright, so a purchase description quietly cost
        the line its SKU and name, leaving a document that described the goods without
        naming them.

        Shared with procurement (`Transfer._procure_buy`), which used to write a bare
        `product.name` — a PO raised by the system read differently from the identical PO
        typed by a buyer, and lost the SKU, the variant attributes and both descriptions.

        `no_variant_values` are the options the LINE carries rather than the variant — the
        vendor is being asked for them just as much as for the colour, so they belong in
        the text the vendor reads. The naming itself is shared with every other document
        offering line-carried options, so a bottle with a sport cap reads identically on a
        purchase order, a quotation and a receipt.
        """
        if not variant:
            return ""
        await variant.fetch_related("product")
        product = variant.product

        await variant.get_display_name()
        identity = variant.display_name or variant.name or (product.name if product else "")
        identity = await get_model("ProductAttributeValue").extend_name(
            identity, no_variant_values or [], custom_values
        )

        # The variant's own `purchase_description` is an unstored mirror of the product's,
        # so read the product field directly — the mirror carries no extra information and
        # reading it would cost a hydration round-trip for the same value.
        purchase_desc = product.purchase_description if product else None
        if purchase_desc:
            return f"{identity}\n{purchase_desc}"
        if vendor_entry and vendor_entry.vendor_product_name:
            return f"{identity}\n{vendor_entry.vendor_product_name}"
        return identity

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    async def create(cls, records):
        await get_model("Product").fill_sole_variants(
            [r for r in records if (r.get("display_type") or "Product") == "Product"]
        )
        result = await super().create(records)
        await cls._stamp_order_agreement(result)
        return result

    async def update(cls, records, **vals):
        if "product" in vals or "product_variant" in vals:
            for record in records:
                await record._guard_product_edit(vals)
        # A line moved to another product without its combination is given the one the
        # product comes in, or none — never the previous product's variant under the new
        # product's name. Only the lines whose product actually MOVES: a save re-submitting
        # the same product keeps the combination it has.
        moving = []
        if "product" in vals and "product_variant" not in vals:
            ref = vals["product"]
            new_id = ref if ref is None or isinstance(ref, int) else ref.id
            moving = [r for r in records if r.product_id != new_id and new_id]
        result = await super().update(records, **vals)
        if moving:
            row = {"product": vals["product"]}
            await get_model("Product").fill_sole_variants([row])
            await cls.update(moving, product_variant=row.get("product_variant"))
        if vals.get("agreement_line"):
            await cls._stamp_order_agreement(records)
        return result

    async def _guard_product_edit(self, vals):
        """Refuse changing WHAT a committed line buys (see `product_locked`).

        Once the order is placed the receipt expects this product in this combination, and
        a billed line was billed for it. A committed line changes the way any committed
        quantity does: reduce it and add the new product as a line of its own.
        """
        def _id(value):
            # Callers pass an id or a record; a record is the only other shape.
            return value if value is None or isinstance(value, int) else value.id

        changed = ("product" in vals and _id(vals["product"]) != self.product_id) or (
            "product_variant" in vals and _id(vals["product_variant"]) != self.product_variant_id
        )
        if changed and self.product_locked:
            raise UserError(
                t(
                    "The product on this line can no longer be changed — the order has "
                    "already been placed or billed. Reduce the quantity and add the new "
                    "product as a separate line."
                )
            )

    async def _stamp_order_agreement(cls, lines):
        """Name the agreement on the order header once a line draws against it.

        The header is what the agreement's Orders count and the order list read, and a line
        priced from an agreement — picked by hand on an ordinary RFQ, or raised by
        replenishment — would otherwise leave an order that says it came from no agreement.
        An order is drawn against ONE agreement: `agreement_terms` only looks inside the
        header's once it is set, and confirming checks that every line agrees.
        """
        AgreementLine = get_model("PurchaseAgreementLine")
        for line in lines:
            if not line.agreement_line_id or not line.order_id:
                continue
            await line.fetch_related("order")
            if line.order.agreement_id:
                continue
            item = await AgreementLine.filter(id=line.agreement_line_id).first()
            if item:
                await line.order.update(agreement=item.agreement_id)

    @Model.ui_effect("product")
    async def on_product_template_change(self):
        """Resolve the picked product to a variant, or ask how many of each.

        Picking a product answers the line completely when it comes in one form. When it
        comes in several it answers nothing yet — and a buyer ordering a run of sizes is
        not filling in one line, they are filling in a grid. So this hands the question to
        the matrix rather than making them add twenty lines by hand.
        """
        if not self.product:
            self.product_variant = None
            await self.on_product_change()
            return

        await self.fetch_related("product", "product_variant", "product_variant__product")

        # ALREADY ANSWERED — picking a variant directly fills the product in from it, and
        # that fill must not read as "the buyer chose a product" and re-open the matrix
        # over a line that is already resolved.
        answered = bool(
            self.product_variant
            and self.product_variant.product
            and self.product_variant.product.id == self.product.id
        )
        if answered:
            # …unless the buyer is asking to CHANGE the answer: the picker's "Edit
            # Configuration" re-runs this effect with `reask` naming the field. The grid
            # stands for this product's presence on the order — a grid showing one number,
            # on an order carrying more lines of the same product, reads as if the others
            # were lost — so it opens on every line of it that can still change, and
            # answers each of those lines by id. Read off the rows AS THEY ARE ON SCREEN
            # (`reask_rows`), never the stored order: lines just added are not stored yet,
            # saved ones may carry unsaved edits. Nothing changes if it is dismissed.
            ctx = self.ctx
            if ctx.get("reask") == "product":
                quantities, custom, cells = await _matrix_state(self, ctx.get("reask_rows"))
                await self._ask_for_quantities(
                    quantities=quantities, custom_values=custom, rows_by_cell=cells
                )
            return

        variant = await self.product.sole_variant()
        if variant is not None:
            self.product_variant = variant
            await self.on_product_change()
            return

        # Nothing to derive yet — clear a variant left over from a previous product rather
        # than leaving the line describing one product and priced as another.
        self.product_variant = None
        await self.on_product_change()

        await self._ask_for_quantities()

    async def _ask_for_quantities(self, quantities=None, custom_values=None, rows_by_cell=None):
        """Open the quantity matrix for this row's product, pre-filled with `quantities`.

        One request for both ways in — picking a product that comes in several forms, and
        asking to change the answers already given — so the two cannot open differently.
        Picking answers with new rows (the first fills the row that asked). Re-asking also
        passes `rows_by_cell`, so the answer addresses the lines already there by id
        (see `ProductMatrix.action_add`).
        """
        await self.fetch_related("order")
        ctx = {
            "default_order": self.order.id if self.order else None,
            "default_product": self.product.id,
        }
        if quantities:
            ctx["default_quantities"] = quantities
            ctx["default_custom_values"] = custom_values or {}
        if rows_by_cell:
            ctx["default_rows_by_cell"] = rows_by_cell
        action = {
            "type": "wizard",
            "model": "ProductMatrix",
            "title": t("Choose Quantities"),
            # MANY rows, not one: a matrix answers with a quantity per combination, so
            # it fills in as many lines as the buyer entered — into the grid they are
            # already typing in, never by writing them server-side behind a save.
            "target": "rows",
            "derive_from": "product_variant",
            "ctx": ctx,
        }
        self.request_ui_action(action)

    @Model.ui_effect("product_variant")
    async def on_product_change(self):
        """Clearing the product takes its options with it.

        Options belong to the product that was cleared; leaving them would describe the
        next product with the previous one's lid and engraving. Everything picking a
        product DECIDES — description, unit, agreement, taxes, price — is the line's own
        derivation (`compute_from_product`, `compute_unit_price`) and follows on the form
        through those, as it does on every other path.
        """
        if self.product_variant:
            return
        self.no_variant_values = [["clear", []]]
        self.custom_values = {}

    @Model.ui_effect("quantity")
    async def on_quantity_change(self):
        """Re-price for the vendor's quantity break as the buyer types a quantity.

        Deliberately a form effect and not a dependency of the price: a quantity written
        anywhere else — replenishment topping up an RFQ — must not replace a price somebody
        negotiated. Only a price the vendor's list sets moves; an agreed price is one price
        whatever the quantity, and a cost fallback is no quote at all.
        """
        if not self.is_vendor_priced() or self.agreement_line_id:
            return
        terms = await self.price_terms()
        if terms["source"] == "Vendor":
            self.unit_price = terms["unit_price"]

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("product_variant", "display_type")
    def validate_product_required(self):
        """Ensure product is set for product lines."""
        if self.display_type == "Product" and not self.product_variant:
            raise ValidationError("Product is required.")

    @Model.validate("quantity")
    def validate_quantity(self):
        """Ensure quantity is positive for product lines."""
        if self.display_type == "Product" and (self.quantity) <= 0:
            raise ValidationError("Quantity must be greater than zero.")

    @Model.validate("discount")
    def validate_discount(self):
        """Ensure discount is within valid range."""
        if self.discount and (self.discount < 0 or self.discount > 100):
            raise ValidationError("Discount must be between 0 and 100.")

    @Model.validate("uom", "product_variant")
    async def validate_uom_category(self):
        """Ensure selected UoM is compatible with product's UoM (same category)."""
        if not self.uom or not self.product_variant:
            return
        await self.fetch_related("uom", "product_variant")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product:
            return
        await product.fetch_related("uom")
        product_uom = product.uom
        if not product_uom:
            return
        if not await self.uom.is_compatible(product_uom):
            await self.uom.fetch_related("category")
            await product_uom.fetch_related("category")
            uom_cat = self.uom.category.name if self.uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                t(
                    "UoM '{uom_name}' ({uom_cat}) is not compatible with "
                    "product UoM '{product_uom_name}' ({product_cat}). "
                    "Please select a UoM from the same category.",
                    uom_name=self.uom.name,
                    uom_cat=uom_cat,
                    product_uom_name=product_uom.name,
                    product_cat=product_cat,
                )
            )


async def _matrix_state(line, rows):
    """The quantity grid for `line`'s product, from the order's rows on screen.

    Returns `(quantities, custom, rows_by_cell)`: the total per cell, the option text in
    play, and which lines sit in each cell (`{key: {ids, quantity, custom}}`) so the
    grid's answer can address them by id.

    `rows` are the lines grid's live rows as the client holds them (`reask_rows`) — the
    only place a line added but not yet saved, or an unsaved edit, can be seen; the stored
    order cannot show either. Without them (a line edited in its own form) the grid opens
    on `line` alone. Lines whose product is LOCKED (`product_locked` — billed, or saved on
    a placed order) are left out: the grid offers only what can still change, and its
    answer could not be saved over them anyway. Two lines of one combination share a
    cell, summed, since a cell shows one number. Rows are hydrated as lines so they are
    read with the ORM's own typing, not by picking at the client's payload shapes.

    Module-level, not a method: it reads a set of rows, not a record.
    """
    Line = get_model("PurchaseOrderLine")
    Matrix = get_model("ProductMatrix")
    product_id = line.product.id if line.product else None
    # Each candidate travels with the id the CLIENT knows it by — an unsaved row's
    # temporary key is how the answer finds it again, so it is taken from the posted row,
    # never from the hydrated record.
    if rows:
        candidates = [(row.get("id"), await Line.new(row, init_mode=False)) for row in rows]
    else:
        candidates = [(line.id, line)]

    # The lock is a fact about the STORED line (what it has been committed to), so it is
    # read from there — one query for every saved row — rather than recomputed from a
    # payload that carries no order state.
    saved = [row_id for row_id, _c in candidates if isinstance(row_id, int) and row_id > 0]
    locked = (
        {stored.id for stored in await Line.filter(id__in=saved).all() if stored.product_locked}
        if saved
        else set()
    )

    quantities = {}
    custom = {}
    cells = {}
    for row_id, candidate in candidates:
        if candidate.display_type not in (None, "Product") or not candidate.product_variant:
            continue
        if row_id in locked:
            continue
        await candidate.fetch_related(
            "product", "product_variant__attribute_values", "no_variant_values"
        )
        if not candidate.product or candidate.product.id != product_id:
            continue
        # The whole selection, both halves: the values that define the variant and the
        # ones the line carries. That is what a cell key is, so a line lands in its cell.
        combination = [v.id for v in (candidate.product_variant.attribute_values or [])]
        combination += [v.id for v in (candidate.no_variant_values or [])]
        key = Matrix._cell_key(combination)
        qty = candidate.quantity
        quantities[key] = quantities.get(key, 0.0) + qty
        line_custom = dict(candidate.custom_values or {})
        custom.update(line_custom)
        cell = cells.setdefault(key, {"ids": [], "quantity": 0.0, "custom": line_custom})
        cell["ids"].append(row_id)
        cell["quantity"] += qty
    return quantities, custom, cells
