# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.context import env_ctx


async def _quote_in(entry, requisition):
    """A vendor price-list entry's price in the requisition's currency. A vendor price
    carries its OWN currency (vendors quote in theirs); the estimate is denominated in the
    requisition's."""
    await entry.fetch_related("currency")
    return await amount_in(
        entry.price, entry.currency, requisition.currency if requisition else None,
        company_id=requisition.company_id if requisition else None,
    )


class PurchaseRequisition(Model):
    """An internal purchase request that purchasing turns into purchase order(s).

    The requisition captures *demand only* — it carries no vendor. On conversion, a
    wizard resolves each line's supplier from the product's supplier list
    (``ProductVendor``) and groups the lines into one PO per vendor (see
    ``RequisitionOrderWizard``); the buyer reviews and can override.

    Flow: Draft → Done. The *approval step* is NOT hand-rolled here — it's delegated to
    the generic approvals module: configure an ApprovalRule on PurchaseRequisition with
    blocking_actions including 'action_create_order', and the engine auto-creates the
    approval request and blocks ordering until it's approved. With no rule (or the
    module absent), the requisition converts straight away.

    The whole feature is opt-in via the ``purchase_use_requisitions`` setting (off by
    default — most companies raise a PO/RFQ directly).
    """

    _verbose_name = "Purchase Requisition"
    _track = True
    _order_by = ["id DESC"]
    _collaborate = True
    _follow_fields = ["requester"]
    # Done means the need has become purchase orders (or a tender's award); editing it
    # afterwards would describe a request nobody is acting on. Cancelled is closed too, and
    # reopens through Reset to Draft — which moves only `state`.
    _controlled_edits = [{
        "rows": True,
        "id": "requisition_closed",
        "condition": "Q(state__in=['Done', 'Cancelled'])",
        "exclusions": ["state"],
        "message": "This requisition is closed. Reset a cancelled one to draft to change it; "
        "a done one has been ordered, so change its purchase orders instead.",
    }]

    name = Char(max_length=100, required=True, description="Reference")
    requester = ManyToOne(
        "User",
        related_name="purchase_requisitions",
        description="Requested By",
        on_delete="SET NULL",
        default=lambda self: self._default_requester(),
        filter="Q(groups__identifier='core_internal')",
    )
    vendor = ManyToOne(
        "Contact",
        related_name="purchase_requisitions",
        description="Suggested Vendor",
        on_delete="SET NULL",
        hint="Optional. Only a hint used when resolving suppliers at ordering time — the "
        "actual vendor is picked from each product's supplier list on conversion, not here.",
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )
    state = Selection(
        choices=["Draft", "Done", "Cancelled"],
        default="Draft",
        description="Status",
    )
    company = ManyToOne(
        "Company",
        related_name="purchase_requisitions",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="purchase_requisitions",
        description="Currency",
        on_delete="RESTRICT",
        default=lambda self: self._default_currency(),
        hint="Currency for the estimated line prices; defaults to the company currency.",
    )
    notes = Text(description="Justification")
    purchase_order = ManyToOne(
        "PurchaseOrder",
        related_name="requisitions",
        description="Purchase Order",
        on_delete="SET NULL",
    )
    lines = OneToMany(
        "PurchaseRequisitionLine",
        related_name="requisition",
        description="Requested Items",
        clone=True,
    )

    def _default_requester(self):
        env = env_ctx.get()
        return env.user.id if (env and env.user) else None

    def _default_company(self):
        # New requisition belongs to the user's current (default) company — env.company_id,
        # not the arbitrary first of the view multi-select.
        env = env_ctx.get()
        return env.company_id if env else None

    async def _default_currency(self):
        """Company currency (or first available), resolved at form-open so the estimated-
        price Monetary shows a currency immediately — not only after save."""
        env = env_ctx.get()
        company_id = env.default_company_id if env else None
        if company_id:
            Company = get_model("Company")
            company = await Company.filter(id=company_id).prefetch_related("currency").first()
            if company and company.currency:
                return company.currency.id
        Currency = get_model("Currency")
        fallback = await Currency.filter(name="USD").first() or await Currency.filter().first()
        return fallback.id if fallback else None

    async def action_cancel(self):
        if self.state != "Draft":
            raise UserError("Only a draft requisition can be cancelled.")
        await self.update(state="Cancelled")

    async def action_reset_to_draft(self):
        """Reopen a cancelled requisition. A Done one has already become orders, so
        reopening it would let the same need be ordered twice."""
        if self.state != "Cancelled":
            raise UserError("Only a cancelled requisition can be reset to draft.")
        await self.update(state="Draft")

    async def action_create_order(self):
        """Open the conversion wizard to resolve suppliers and raise the order(s).

        This is the action an approval rule should gate (blocking_actions) so it only
        succeeds once the requisition is approved. The wizard resolves each line's vendor
        from the product supplier list and groups into one PO per vendor.
        """
        if self.state != "Draft":
            raise UserError("Only a draft requisition can be turned into an order.")
        await self.fetch_related("lines")
        product_lines = [l for l in (self.lines or []) if l.quantity and l.quantity > 0]
        if not product_lines:
            raise UserError("This requisition has no items to order.")

        return {
            "type": "wizard",
            "model": "RequisitionOrderWizard",
            "title": t("Create Orders"),
            "ctx": {"active_id": self.id, "default_requisition": self.id},
        }


class PurchaseRequisitionLine(Model):
    """A requested product + quantity on a purchase requisition."""

    _verbose_name = "Requisition Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]

    requisition = ManyToOne(
        "PurchaseRequisition",
        related_name="lines",
        required=True,
        description="Requisition",
        on_delete="CASCADE",
    )
    sequence = Integer(default=10, description="Sequence")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="purchase_requisition_lines",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        filter="Q(purchase_allowed=True)",
    )
    # What picking the product decides — the wording, the unit and the estimate — is the
    # LINE's rule (`compute_from_product`, `compute_estimated_price`), so a line raised
    # through the API or an import is described, measured and priced exactly as one picked
    # on the form. Each stays editable: a value somebody typed stands until the product
    # (or, for the estimate, the quantity) changes.
    description = Char(
        max_length=255,
        description="Description",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    quantity = Float(default=1.0, description="Quantity", precision="uom__rounding", suffix_field="uom")
    uom = ManyToOne(
        "UoM",
        related_name="purchase_requisition_lines",
        description="Unit",
        on_delete="RESTRICT",
        hint="Purchasing unit; defaults to the product's unit of measure.",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="purchase_requisition_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    estimated_price = Monetary(
        description="Estimated Price",
        currency_field="currency",
        calculate="compute_estimated_price",
        store=True,
        readonly=False,
    )
    currency = ManyToOne(
        "Currency",
        related_name="purchase_requisition_lines",
        description="Currency",
        on_delete="RESTRICT",
        related_field="requisition__currency",
        store=False,
    )

    @Model.calculate("product_variant")
    async def compute_from_product(self):
        """The product's name and its own unit. Cleared with the product — a request line
        left describing a product it no longer names is what the buyer sources."""
        await self.fetch_related(
            "product_variant", "product_variant__product", "product_variant__product__uom"
        )
        for line in self:
            variant = line.product_variant
            product = variant.product if variant else None
            if not variant:
                line.description = ""
                line.uom = None
                continue
            await variant.get_display_name()
            line.description = variant.display_name or ""
            line.uom = product.uom if product else None

    @Model.calculate("product_variant", "quantity", "requisition")
    async def compute_estimated_price(self):
        """Estimate the price from the product's supplier list, so the line doesn't sit at 0.

        The same source the conversion wizard resolves from, at this quantity (price
        breaks), in the requisition's currency; the buyer can still override. Left at 0
        only when the product has no supplier price on file. One supplier-list lookup for
        the whole page.
        """
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product_variant", "requisition", "requisition__currency"
        )
        entries = await get_model("ProductVendor").best_entries([
            {
                "product": line.product_variant.product_id,
                "product_variant": line.product_variant_id,
                "quantity": line.quantity or 1.0,
            }
            if line.product_variant else None
            for line in lines
        ])
        for line, entry in zip(lines, entries):
            if not entry or not entry.price:
                line.estimated_price = 0.0
                continue
            line.estimated_price = await _quote_in(entry, line.requisition)
