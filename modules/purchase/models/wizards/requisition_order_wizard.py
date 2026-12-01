# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class RequisitionOrderWizard(Model):
    """Turn an approved requisition into purchase order(s).

    The requisition carries no vendor — the supplier is resolved *here*, from each
    product's supplier list (``ProductVendor.get_best_vendor``), and the lines are
    grouped into **one PO per vendor**. The buyer reviews the proposed vendor + price
    per line, can override either, then confirms. A line whose product has no supplier
    blocks until a vendor is chosen. This is why the vendor never belongs on the
    requisition itself: it's derived from what's being bought, or decided at conversion.
    """

    _transient = True
    _verbose_name = "Create Orders"

    requisition = ManyToOne(
        "PurchaseRequisition",
        related_name="order_wizards",
        required=True,
        on_delete="CASCADE",
        description="Requisition",
    )
    lines = OneToMany(
        "RequisitionOrderWizardLine",
        related_name="wizard",
        description="Items to Order",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Seed one wizard line per requisition line, each pre-resolved to its best
        vendor + price. If the requisition names a suggested vendor, prefer it; fall
        back to the product's default supplier when the suggestion can't supply."""
        defaults = await super()._default_get(context)
        if not context:
            return defaults

        req_id = context.get("active_id") or context.get("default_requisition")
        if not req_id:
            return defaults
        defaults["requisition"] = req_id

        Requisition = get_model("PurchaseRequisition")
        ProductVendor = get_model("ProductVendor")
        AgreementLine = get_model("PurchaseAgreementLine")
        req = (
            await Requisition.filter(id=req_id)
            .prefetch_related(
                "lines",
                "lines__product_variant",
                "lines__product_variant__product",
                "lines__product_variant__product__uom",
                "lines__uom",
                "vendor",
                "currency",
            )
            .first()
        )
        if not req:
            return defaults

        WizardLine = get_model("RequisitionOrderWizardLine")
        suggested_vendor_id = req.vendor.id if req.vendor else None
        req_currency = req.currency
        rows = []
        for line in req.lines or []:
            if not line.quantity or line.quantity <= 0:
                continue
            variant = line.product_variant
            product = variant.product if variant else None
            vendor = None
            price = line.estimated_price
            currency = req_currency
            # Unit from the requisition line, else the product's own UoM.
            uom = line.uom or (product.uom if product else None)
            if product:
                entry = await ProductVendor.get_best_vendor(
                    product=product.id,
                    quantity=line.quantity,
                    vendor=suggested_vendor_id,
                    product_variant=variant.id if variant else None,
                )
                # Suggested vendor doesn't stock this item → fall back to any supplier.
                if not entry and suggested_vendor_id:
                    entry = await ProductVendor.get_best_vendor(
                        product=product.id,
                        quantity=line.quantity,
                        product_variant=variant.id if variant else None,
                    )
                if entry:
                    await entry.fetch_related("currency", "vendor_uom", "vendor")
                    vendor = entry.vendor
                    price = entry.price or price
                    if entry.currency:
                        currency = entry.currency  # quote is in the vendor's currency
                    if entry.vendor_uom:
                        uom = entry.vendor_uom
            # A blanket agreement with the vendor this line lands on outranks its price list,
            # and the grid shows that price so the buyer reviews the figure the order will
            # carry. With no vendor resolved, the suggested vendor's agreement still counts.
            agreed = await AgreementLine.find_applicable(
                vendor=vendor or suggested_vendor_id,
                variant=variant,
                company=req.company_id,
            ) if variant else None
            if agreed:
                await agreed.fetch_related("agreement", "agreement__vendor", "product_variant__uom")
                vendor = agreed.agreement.vendor
                price = agreed.unit_price
                currency = await agreed.agreement.price_currency()
                uom = agreed.product_variant.uom or uom
            # Materialize each grid row as a transient child instance (not a bare dict),
            # so the wizard's action reads real records — same pattern as the produce grid.
            # Relations are seeded with the RECORD, never its id: an id hydrates into an
            # {id}-only stub with no name, and this row is never re-queryable, so the
            # Product/Unit/Vendor cells would render the raw record number.
            rows.append(
                await WizardLine.new(
                    {
                        "product_variant": variant,
                        "description": line.description or (variant.display_name if variant else ""),
                        "quantity": line.quantity,
                        "uom": uom,
                        "vendor": vendor,
                        "currency": currency,
                        "unit_price": price,
                    },
                    init_mode=False,
                    _skip_defaults=True,
                )
            )
        defaults["lines"] = rows
        return defaults

    async def action_confirm(self):
        """Create one PO per resolved vendor from the reviewed lines, mark the
        requisition Done, and open the result."""
        await self.fetch_related("requisition", "requisition__company", "lines")
        req = self.requisition
        if not req:
            raise UserError("No requisition specified.")
        if req.state != "Draft":
            raise UserError("Only a draft requisition can be turned into orders.")

        rows = [l for l in (self.lines or []) if l.quantity and l.quantity > 0]
        if not rows:
            raise UserError("There is nothing to order.")
        for l in rows:
            await l.fetch_related("vendor", "product_variant", "uom")

        missing = [(l.product_variant.display_name if l.product_variant else "an item") for l in rows if not l.vendor]
        if missing:
            raise UserError(
                t(
                    "Pick a vendor for: {items}. Add the vendor to the product's supplier "
                    "list, or choose one on the line.",
                    items=summarize_list(missing),
                )
            )

        # Group lines by their chosen vendor → one PO each.
        by_vendor = {}
        for l in rows:
            by_vendor.setdefault(l.vendor.id, []).append(l)

        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        orders = []
        for vendor_id, vlines in by_vendor.items():
            po_vals = {"vendor": vendor_id, "origin": req.name}
            if req.company:
                po_vals["company"] = req.company
            order = await PurchaseOrder.create(**po_vals)
            for l in vlines:
                po_line_vals = dict(
                    order=order,
                    display_type="Product",
                    description=l.description or "",
                    product_variant=l.product_variant,
                    quantity=l.quantity,
                    unit_price=l.unit_price,
                )
                if l.uom:
                    po_line_vals["uom"] = l.uom
                # Drawn against the vendor's agreement when one covers it. The PRICE stays the
                # one on the grid: it was shown the agreed price (default_get asks the same
                # question) and the buyer reviewed it before ordering.
                terms = await PurchaseOrderLine.agreement_terms(order, l.product_variant, uom=l.uom)
                if terms:
                    po_line_vals["agreement_line"] = terms["agreement_line"]
                await PurchaseOrderLine.create(**po_line_vals)
            orders.append(order)

        # The requisition links to the first order (the others share its `origin`).
        await req.update(state="Done", purchase_order=orders[0])

        if len(orders) == 1:
            return await get_action(model="PurchaseOrder", record_id=orders[0].id)
        # Company-scoped: `origin` carries the requisition's number as free text, and a
        # number is only unique within its own company.
        return await get_action(
            identifier="purchase_order_action",
            global_filter=f"Q(origin__eq='{req.name}') & Q(company__id__eq={req.company_id})",
        )


class RequisitionOrderWizardLine(Model):
    """One reviewable order line: product + quantity with the resolved vendor + price
    the buyer can override before the PO is raised."""

    _transient = True
    _verbose_name = "Order Line"

    wizard = ManyToOne(
        "RequisitionOrderWizard",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="requisition_order_wizard_lines",
        on_delete="CASCADE",
        description="Product",
        filter="Q(purchase_allowed=True)",
    )
    description = Char(max_length=255, description="Description")
    quantity = Float(default=0.0, precision=3, description="Quantity", suffix_field="uom")
    uom = ManyToOne(
        "UoM",
        related_name="requisition_order_wizard_lines",
        on_delete="SET NULL",
        description="Unit",
        filter="Q(category=product_uom_category)",
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="requisition_wizard_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    vendor = ManyToOne(
        "Contact",
        related_name="requisition_order_wizard_lines",
        on_delete="SET NULL",
        description="Vendor",
        hint="Defaulted from the product's supplier list; override to change who supplies this line.",
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )
    # Set per row when the wizard builds it — the vendor quote's currency, else the
    # requisition's. The company's stands in for a row built any other way.
    currency = ManyToOne(
        "Currency",
        related_name="requisition_order_wizard_lines",
        on_delete="SET NULL",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )
    unit_price = Monetary(default=0.0, description="Unit Price", currency_field="currency")
