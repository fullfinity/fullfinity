import uuid as uuid_lib
from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class PosSale(Model):
    """A point-of-sale transaction (ticket). Built flat in `Draft`, then finalized:
    tenders must cover the total, stock is decremented, and the sale becomes `Done`.

    `uuid` is the idempotency key — set once on the client so a retried finalize
    (online or after offline sync) never double-books stock.
    """

    _verbose_name = "Sale"
    _name_field = "name"
    _track = True

    name = Char(max_length=50, default="New", description="Reference", clone=False)
    uuid = Char(max_length=64, description="Client UUID", index=True, clone=False)

    session = ManyToOne(
        "RegisterSession", related_name="sales", required=True, on_delete="RESTRICT", description="Session"
    )
    register = ManyToOne(
        "PosRegister", related_name="sales", required=True, on_delete="RESTRICT", description="Register"
    )
    company = ManyToOne(
        "Company",
        related_name="pos_sales",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    currency = ManyToOne("Currency", related_name="pos_sales", on_delete="SET NULL", description="Currency")
    customer = ManyToOne("Contact", related_name="pos_sales", on_delete="SET NULL", description="Customer")
    user = ManyToOne(
        "User",
        related_name="pos_sales",
        on_delete="SET NULL",
        default=lambda self: get_current_user(self),
        description="Cashier",
    )
    pricelist = ManyToOne("Pricelist", related_name="pos_sales", on_delete="SET NULL", description="Pricelist")
    tax_rule = ManyToOne("TaxRule", related_name="pos_sales", on_delete="SET NULL", description="Tax Rule")

    state = Selection(
        choices=["Draft", "Done", "Refunded"],
        default="Draft",
        max_length=10,
        clone=False,
        description="Status",
    )
    order_discount_pct = Float(default=0.0, description="Order Discount %")
    coupon = ManyToOne("Coupon", related_name="pos_applied_sales", on_delete="SET NULL", description="Coupon")
    is_refund = Boolean(default=False, description="Is Refund")
    refunded_sale = ManyToOne("PosSale", related_name="refunds", on_delete="SET NULL", description="Refund Of")
    invoice = ManyToOne(
        "FinancialDocument", related_name="pos_sales", on_delete="SET NULL", clone=False, description="Invoice"
    )

    lines = OneToMany("PosSaleLine", related_name="sale", description="Lines")
    tenders = OneToMany("PosTender", related_name="sale", description="Tenders")

    subtotal = Monetary(calculate="calc_amounts", store=True, currency_field="currency", description="Net Subtotal")
    tax_total = Monetary(calculate="calc_amounts", store=True, currency_field="currency", description="Tax")
    total = Monetary(calculate="calc_amounts", store=True, currency_field="currency", description="Total")
    rounded_total = Monetary(
        calculate="calc_amounts", store=True, currency_field="currency", description="Rounded Total"
    )
    rounding_diff = Monetary(
        calculate="calc_amounts", store=True, currency_field="currency", description="Rounding Difference"
    )
    paid = Monetary(calculate="calc_paid", store=True, currency_field="currency", description="Paid")
    tip_total = Monetary(calculate="calc_paid", store=True, currency_field="currency", description="Tips")
    change_due = Monetary(calculate="calc_paid", store=True, currency_field="currency", description="Change Due")

    @Model.calculate("lines", "lines__subtotal", "lines__tax_amount", "lines__total")
    async def calc_amounts(self):
        """Roll line nets/taxes up to the sale, then apply cash rounding to the total."""
        await self.fetch_related("lines", "register", "register__cash_rounding", "currency")
        lines = self.lines or []
        self.subtotal = round_float(sum(l.subtotal or 0 for l in lines), rounding=self._round())
        self.tax_total = round_float(sum(l.tax_amount or 0 for l in lines), rounding=self._round())
        self.total = round_float(self.subtotal + self.tax_total, rounding=self._round())
        rounding = self.register.cash_rounding if self.register else None
        self.rounded_total = rounding.round_amount(self.total) if rounding else self.total
        self.rounding_diff = round_float(self.rounded_total - self.total, rounding=self._round())

    @Model.calculate("tenders", "tenders__amount", "tenders__tip", "rounded_total")
    async def calc_paid(self):
        # `paid` is what settles the goods due (tips are charged on top, tracked
        # separately) — so underpayment and change are computed on amounts only.
        await self.fetch_related("tenders", "currency")
        tenders = self.tenders or []
        self.paid = round_float(sum(t.amount or 0 for t in tenders), rounding=self._round())
        self.tip_total = round_float(sum(t.tip or 0 for t in tenders), rounding=self._round())
        self.change_due = round_float(max(0.0, (self.paid or 0) - (self.rounded_total or 0)), rounding=self._round())

    def _round(self):
        return self.currency.rounding if self.currency else 0.01

    async def create(cls, records):
        Company = get_model("Company")
        for rec in records:
            if not rec.get("uuid"):
                rec["uuid"] = uuid_lib.uuid4().hex
            if not rec.get("currency") and rec.get("company"):
                company = rec["company"]
                cid = company.id if hasattr(company, "id") else company
                comp = await Company.filter(id=cid).first()
                await comp.fetch_related("currency")
                if comp and comp.currency:
                    rec["currency"] = comp.currency.id
        result = await super().create(records)
        for sale in result:
            if not sale.name or sale.name == "New":
                await sale.update(name=f"{await sale._number()}")
        return result

    async def _number(self):
        """Human reference: <register code>-<n within shift>."""
        await self.fetch_related("register")
        code = self.register.code if self.register else "POS"
        n = await get_model("PosSale").filter(session=self.session_id).count()
        return f"{code}-{n:05d}"

    async def start(cls, register, session, customer=None):
        """Open a fresh draft sale on a register/session, inheriting its defaults."""
        await register.fetch_related("pricelist", "tax_rule", "default_customer", "company")
        return await cls.create(
            register=register,
            session=session,
            company=register.company.id if register.company else None,
            customer=(
                customer.id if customer else (register.default_customer.id if register.default_customer else None)
            ),
            pricelist=register.pricelist.id if register.pricelist else None,
            tax_rule=register.tax_rule.id if register.tax_rule else None,
        )

    async def add_line(self, product_variant, qty=1.0, unit_price=None, discount=0.0, lot=None):
        """Convenience: add a line, pricing it from the sale's pricelist when no price is given.
        `lot` (a Lot id) pins the line to a specific lot/serial chosen at the register."""
        await self.fetch_related("pricelist", "tax_rule")
        await product_variant.fetch_related("product", "product__uom", "product__sale_taxes")
        product = product_variant.product
        if unit_price is None:
            if self.pricelist:
                unit_price = await self.pricelist.get_product_price(product_variant, qty, None, None, product.uom)
            else:
                unit_price = await product_variant.get_sale_price()
        taxes = list(product.sale_taxes or [])
        if self.tax_rule:
            taxes = await self.tax_rule.map_tax(taxes)
        line = await get_model("PosSaleLine").create(
            sale=self.id,
            product_variant=product_variant.id,
            description=product.name,
            qty=qty,
            unit_price=unit_price,
            discount=discount,
            uom=product.uom.id if product.uom else None,
            currency=self.currency_id,
            taxes=[["L", t.id] for t in taxes],
            lot=lot,
        )
        return line

    async def checkout(
        cls, register_id, session_id, lines, tenders, customer_id=None, order_discount_pct=0.0, sale_uuid=None
    ):
        """One call from the register UI: build the sale, pay it, finalize. Idempotent
        on sale_uuid — a retried/synced submit returns the same receipt, never re-books."""
        if sale_uuid:
            existing = await cls.filter(uuid=sale_uuid).first()
            if existing and existing.state == "Done":
                return await existing._receipt()
        register = await get_model("PosRegister").filter(id=register_id).first()
        session = await get_model("RegisterSession").filter(id=session_id).first()
        if not register or not session:
            raise MissingError("Register or session not found.")
        customer = await get_model("Contact").filter(id=customer_id).first() if customer_id else None
        sale = await cls.start(register, session, customer=customer)
        if sale_uuid:
            await sale.update(uuid=sale_uuid)
        Variant = get_model("ProductVariant")
        for ln in lines or []:
            variant = await Variant.filter(id=ln.get("variant_id")).first()
            if not variant:
                continue
            await sale.add_line(
                variant,
                qty=ln.get("qty", 1),
                unit_price=ln.get("unit_price"),
                discount=ln.get("discount", 0.0),
                lot=ln.get("lot_id"),
            )
        if order_discount_pct:
            sale = await sale.apply_order_discount(order_discount_pct)
        TenderType = get_model("PosTenderType")
        Coupon = get_model("Coupon")
        for t in tenders or []:
            tt = await TenderType.filter(id=t.get("tender_type_id")).first()
            if not tt:
                continue
            coupon = await Coupon.filter(id=t["coupon_id"]).first() if t.get("coupon_id") else None
            await sale.add_tender(
                tt, t.get("amount", 0.0), coupon=coupon, offline_captured=bool(t.get("offline_captured"))
            )
        sale = await cls.filter(id=sale.id).first()
        await sale.action_finalize()
        return await sale._receipt()

    async def quote(cls, register_id, session_id, lines, customer_id=None, order_discount_pct=0.0, sale_uuid=None):
        """Build/refresh a DRAFT sale from the cart and return authoritative totals
        (subtotal/tax/total) — so the pay screen knows the real amount due before
        tendering. Keyed on sale_uuid so quote -> pay is one sale."""
        sale = await cls.filter(uuid=sale_uuid).first() if sale_uuid else None
        if sale and sale.state == "Done":
            return await sale._totals()
        if not sale:
            register = await get_model("PosRegister").filter(id=register_id).first()
            session = await get_model("RegisterSession").filter(id=session_id).first()
            if not register or not session:
                raise MissingError("Register or session not found.")
            customer = await get_model("Contact").filter(id=customer_id).first() if customer_id else None
            sale = await cls.start(register, session, customer=customer)
            if sale_uuid:
                await sale.update(uuid=sale_uuid)
        else:
            if customer_id is not None:
                await sale.update(customer=customer_id)
            await get_model("PosSaleLine").filter(sale=sale.id).delete()
        Variant = get_model("ProductVariant")
        for ln in lines or []:
            variant = await Variant.filter(id=ln.get("variant_id")).first()
            if variant:
                await sale.add_line(
                    variant, qty=ln.get("qty", 1), unit_price=ln.get("unit_price"), discount=ln.get("discount", 0.0)
                )
        await sale.apply_order_discount(order_discount_pct or 0.0)
        sale = await cls.filter(id=sale.id).first()
        return await sale._totals()

    async def pay(cls, sale_uuid, tenders):
        """Add tenders to a quoted draft and finalize it -> receipt. Idempotent."""
        sale = await cls.filter(uuid=sale_uuid).first()
        if not sale:
            raise MissingError("Sale not found.")
        if sale.state == "Done":
            return await sale._receipt()
        TenderType = get_model("PosTenderType")
        Coupon = get_model("Coupon")
        for t in tenders or []:
            tt = await TenderType.filter(id=t.get("tender_type_id")).first()
            if not tt:
                continue
            coupon = await Coupon.filter(id=t["coupon_id"]).first() if t.get("coupon_id") else None
            await sale.add_tender(
                tt, t.get("amount", 0.0), coupon=coupon, offline_captured=bool(t.get("offline_captured"))
            )
        sale = await cls.filter(id=sale.id).first()
        await sale.action_finalize()
        return await sale._receipt()

    async def collect_terminal(cls, sale_uuid, tender_type_id, amount, tip=0.0, collect_ref=None):
        """Drive a card-present terminal capture for a quoted sale, then attach the
        resulting tender. Online-only. The provider sends the amount to an
        internet-connected reader (no IoT box); on capture a `PaymentTransaction`
        (Captured) and the linked `PosTender` are created.

        `collect_ref` is a client-supplied idempotency key (one per card press):
        a retried collect with the same ref never starts a second charge — it
        returns the in-flight or captured result of the first."""
        sale = await cls.filter(uuid=sale_uuid).first()
        if not sale:
            raise MissingError("Sale not found. Quote the cart before collecting payment.")
        if sale.state == "Done":
            return {"status": "captured", "already": True}

        tt = await get_model("PosTenderType").filter(id=tender_type_id).first()
        if not tt:
            raise MissingError("Tender type not found.")
        await tt.fetch_related("integration")
        if not tt.integration:
            raise UserError(f"Tender '{tt.name}' has no payment provider configured.")
        # The reader belongs to this till (the register↔tender link), not the tender.
        reader = await cls._terminal_reader(sale.register_id, tt.id)
        if not reader:
            raise UserError(f"Tender '{tt.name}' has no card reader configured for this register.")

        amount = float(amount or 0)
        tip = float(tip or 0)
        PaymentTransaction = get_model("PaymentTransaction")
        # Idempotency: a retried press (same collect_ref) returns the first result.
        if collect_ref:
            with elevate():
                prior = await PaymentTransaction.filter(reference=collect_ref).first()
            if prior:
                return await cls._terminal_result(prior)
        vals = {
            "integration": tt.integration.id,
            "amount": round_float(amount + tip, rounding=sale._round()),
            "currency": sale.currency_id,
            "company": sale.company_id,
            "contact": sale.customer_id,
            "document_model": "PosSale",
            "document_id": sale.id,
            "state": "Pending",
            "pending_action_data": {
                "pos_tender_type_id": tt.id,
                "pos_amount": amount,
                "pos_tip": tip,
                "pos_sale_uuid": sale_uuid,
            },
        }
        if collect_ref:
            vals["reference"] = collect_ref
        with elevate():
            txn = await PaymentTransaction.create(**vals)
            result = await tt.integration.terminal_collect(txn, reader, amount, tip) or {}
            status = result.get("status", "failed")
            details = result.get("payment_method_details") or {}
            await txn.process_gateway_response(
                status=status,
                gateway_reference=result.get("gateway_reference"),
                error_message=result.get("error_message"),
                payment_method_type="card_present",
                payment_method_details=details or None,
            )
        return await cls._terminal_result(txn)

    async def _terminal_result(cls, transaction):
        """Shape an electronic-collection result from the persisted transaction
        (used by the fresh capture and the idempotent retry path alike)."""
        with elevate():
            txn = await get_model("PaymentTransaction").filter(id=transaction.id).first()
        details = txn.payment_method_details or {}
        state_map = {"Captured": "captured", "Failed": "failed", "Cancelled": "cancelled", "Refunded": "refunded"}
        status = state_map.get(txn.state, "pending")
        out = {
            "status": status,
            "transaction_reference": txn.reference,
            "brand": details.get("brand"),
            "last4": details.get("last4"),
            "error": txn.error_message,
        }
        if status == "captured":
            tender = await get_model("PosTender").filter(transaction=txn.id).first()
            out["tender_id"] = tender.id if tender else None
        return out

    async def collect_qr(cls, sale_uuid, tender_type_id, amount, collect_ref=None):
        """Open a dynamic-QR / account-to-account collection for a quoted sale.
        Returns the QR payload to render on the customer display; the provider's
        webhook confirms the payment and creates the `PosTender` asynchronously
        (poll `terminal_status`). Online-only."""
        sale = await cls.filter(uuid=sale_uuid).first()
        if not sale:
            raise MissingError("Sale not found. Quote the cart before collecting payment.")
        if sale.state == "Done":
            return {"status": "captured", "already": True}

        tt = await get_model("PosTenderType").filter(id=tender_type_id).first()
        if not tt:
            raise MissingError("Tender type not found.")
        await tt.fetch_related("integration")
        if not tt.integration:
            raise UserError(f"Tender '{tt.name}' has no payment provider configured.")

        amount = float(amount or 0)
        PaymentTransaction = get_model("PaymentTransaction")
        # Idempotency: a retried press (same collect_ref) reuses the open QR.
        if collect_ref:
            with elevate():
                prior = await PaymentTransaction.filter(reference=collect_ref).first()
            if prior:
                return {"status": "pending", "transaction_reference": prior.reference, "reused": True}
        vals = {
            "integration": tt.integration.id,
            "amount": amount,
            "currency": sale.currency_id,
            "company": sale.company_id,
            "contact": sale.customer_id,
            "document_model": "PosSale",
            "document_id": sale.id,
            "state": "Draft",
            "pending_action_data": {
                "pos_tender_type_id": tt.id,
                "pos_amount": amount,
                "pos_tip": 0.0,
                "pos_sale_uuid": sale_uuid,
            },
        }
        if collect_ref:
            vals["reference"] = collect_ref
        with elevate():
            txn = await PaymentTransaction.create(**vals)
            result = await txn.initiate_payment() or {}
        return {
            "status": "pending",
            "transaction_reference": txn.reference,
            "qr_data": result.get("qr_data"),
            "qr_image_url": result.get("qr_image_url"),
        }

    async def terminal_status(cls, transaction_reference):
        """Poll an electronic collection's state (for the QR/card wait screen)."""
        PaymentTransaction = get_model("PaymentTransaction")
        with elevate():
            txn = await PaymentTransaction.filter(reference=transaction_reference).first()
            if not txn:
                return {"status": "not_found"}
            state_map = {
                "Captured": "captured",
                "Failed": "failed",
                "Cancelled": "cancelled",
                "Refunded": "refunded",
            }
            out = {"status": state_map.get(txn.state, "pending"), "error": txn.error_message}
            if txn.state == "Captured":
                tender = await get_model("PosTender").filter(transaction=txn.id).first()
                out["tender_id"] = tender.id if tender else None
        return out

    async def cancel_terminal(cls, transaction_reference):
        """Abort an in-progress electronic collection (cashier cancel)."""
        PaymentTransaction = get_model("PaymentTransaction")
        with elevate():
            txn = await PaymentTransaction.filter(reference=transaction_reference).first()
            if not txn:
                raise MissingError("Transaction not found.")
            await txn.fetch_related("integration")
            data = txn.pending_action_data or {}
            tt_id = data.get("pos_tender_type_id")
            reader = None
            if tt_id and txn.document_id:
                sale = await cls.filter(id=txn.document_id).first()
                if sale:
                    reader = await cls._terminal_reader(sale.register_id, tt_id)
            if txn.integration and reader:
                try:
                    await txn.integration.terminal_cancel(reader, transaction=txn)
                except NotImplementedError:
                    pass
            if txn.state in ("Draft", "Pending", "Authorized"):
                await txn.action_cancel()
        return {"status": "cancelled"}

    async def _terminal_reader(cls, register_id, tender_type_id):
        """The card reader configured for a tender at a specific register (the
        per-till value on the register↔tender link)."""
        Link = get_model("FkPosRegisterTenderType")
        link = await Link.filter(pos_register=register_id, pos_tender_type=tender_type_id).first()
        return link.terminal_reference if link else None

    async def recent_sales(cls, session_id, limit=50):
        """Completed sales in a session, for the register's refund picker."""
        out = []
        sales = await cls.filter(session=session_id, state="Done").order_by("id DESC").all()
        for s in sales[:limit]:
            await s.fetch_related("customer")
            refunded = (not s.is_refund) and await cls.filter(refunded_sale=s.id, state="Done").exists()
            out.append(
                {
                    "uuid": s.uuid,
                    "name": s.name,
                    "total": float(s.rounded_total or 0),
                    "customer": s.customer.name if s.customer else None,
                    "is_refund": bool(s.is_refund),
                    "refunded": bool(refunded),
                }
            )
        return out

    async def refundable_lines(cls, sale_uuid):
        """A completed sale's lines with the quantity still refundable on each (original
        qty minus what prior refunds already returned), for the line-level refund picker."""
        sale = await cls.filter(uuid=sale_uuid, state="Done").first()
        if not sale:
            raise MissingError("Completed sale not found.")
        if sale.is_refund:
            raise UserError("A refund cannot itself be refunded.")
        await sale.fetch_related("lines", "lines__uom")
        already = await cls._refunded_qty_by_line(sale)
        out = []
        for line in sale.lines or []:
            sold = abs(line.qty or 0)
            remaining = sold - already.get(line.id, 0.0)
            if remaining <= 1e-9:
                continue
            out.append(
                {
                    "line_id": line.id,
                    "description": line.description,
                    "sold_qty": sold,
                    "refundable_qty": round(remaining, 6),
                    "unit_price": float(line.unit_price or 0),
                    "uom_rounding": float(line.uom.rounding) if line.uom and line.uom.rounding else 1.0,
                }
            )
        return out

    async def _refunded_qty_by_line(cls, original):
        """How much of each original line has already been refunded (across Done refunds)."""
        out = {}
        prior = await cls.filter(refunded_sale=original.id, state="Done").all()
        for r in prior:
            await r.fetch_related("lines")
            for rl in r.lines or []:
                if rl.refunded_line_id:
                    out[rl.refunded_line_id] = out.get(rl.refunded_line_id, 0.0) + abs(rl.qty or 0)
        return out

    async def _refund_core(cls, original, session, line_qtys):
        """Build a refund for the given per-line quantities, push the money back across the
        original tenders proportionally (each card/QR leg on its provider, cash from the
        drawer), finalize (stock returns, the close GL reverses), and return the receipt."""
        refund = await cls.refund_from(original, session=session, line_qtys=line_qtys)
        refund = await cls.filter(id=refund.id).first()
        refund_amount = abs(float(refund.rounded_total or 0))
        if refund_amount == 0:
            raise UserError("Nothing to refund.")

        await original.fetch_related(
            "tenders", "tenders__tender_type", "tenders__tender_type__integration", "tenders__transaction"
        )
        orig_total = abs(float(original.rounded_total or 0)) or refund_amount
        PosTender = get_model("PosTender")
        tenders = [t for t in (original.tenders or []) if (t.amount or 0) and t.tender_type]
        allocated = 0.0
        for i, tender in enumerate(tenders):
            tt = tender.tender_type
            # Proportional share of the refund; the last leg absorbs the rounding remainder
            # so the legs sum exactly to the refund amount.
            if i == len(tenders) - 1:
                share = round(refund_amount - allocated, 2)
            else:
                share = round(refund_amount * (float(tender.amount or 0) / orig_total), 2)
            allocated += share
            if share == 0:
                continue
            txn = tender.transaction
            # Electronic leg: refund on the provider before recording the money-out tender.
            if txn and tt.integration:
                with elevate():
                    await tt.integration.fetch_related("module")
                    if txn.state != "Refunded":  # never refund the gateway twice
                        result = await tt.integration.terminal_refund(txn, share) or {}
                        if not result.get("success"):
                            raise UserError(
                                f"Card refund failed for {tt.name}: {result.get('error_message') or 'unknown error'}."
                            )
                        # Mark the transaction refunded only once its whole amount is back.
                        if round(share, 2) >= round(float(tender.amount or 0), 2):
                            await txn.update(state="Refunded")
            await PosTender.create(
                sale=refund.id,
                tender_type=tt.id,
                amount=-share,
                transaction=tender.transaction_id,
                currency=refund.currency_id,
            )

        refund = await cls.filter(id=refund.id).first()
        await refund.action_finalize()
        return await refund._receipt()

    async def receipt_for(cls, sale_uuid):
        """Re-fetch a completed sale's receipt data, for reprinting from past sales."""
        sale = await cls.filter(uuid=sale_uuid, state="Done").first()
        if not sale:
            raise MissingError("Completed sale not found.")
        return await sale._receipt()

    async def email_receipt(cls, sale_uuid, email=None):
        """Email a completed sale's receipt to the customer (or a given address), via the
        standard email queue. (SMS would need an SMS-provider integration, which the
        platform doesn't have yet.)"""
        sale = await cls.filter(uuid=sale_uuid, state="Done").first()
        if not sale:
            raise MissingError("Completed sale not found.")
        await sale.fetch_related("customer")
        to = (email or "").strip() or (sale.customer.email if sale.customer else None)
        if not to:
            raise UserError("No email address — set one on the customer or enter one.")
        receipt = await sale._receipt()
        body = await sale._receipt_email_html(receipt)
        await get_model("Message").queue_email(
            author=await get_current_user(sale),
            contact_emails=[to],
            subject=f"Receipt {receipt.get('name') or ''}".strip(),
            body=body,
            company=sale.company_id,
        )
        return {"ok": True, "email": to}

    async def _receipt_email_html(self, receipt):
        """Render a simple HTML receipt for emailing (mirrors the printed receipt:
        company header, lines, the per-component tax breakdown, tenders, total)."""
        from html import escape as e

        await self.fetch_related("company", "company__currency")
        comp = self.company
        cur = comp.currency if comp else None
        sym = cur.symbol if cur else ""
        r = (cur.rounding if cur and cur.rounding else 0.01) or 0.01
        rs = "%g" % r
        dp = len(rs.split(".")[1]) if "." in rs else 0
        m = lambda n: f"{sym}{float(n or 0):.{dp}f}"  # noqa: E731

        head = ""
        if comp:
            if comp.name:
                head += f"<div style='font-size:16px;font-weight:700'>{e(comp.name)}</div>"
            for v in [comp.street, comp.city]:
                if v:
                    head += f"<div style='color:#555'>{e(v)}</div>"
            if comp.tax_number:
                head += f"<div style='color:#555'>Tax ID: {e(comp.tax_number)}</div>"

        rows = "".join(
            f"<tr><td>{e(str(l.get('qty')))} × {e(l.get('description') or '')}</td>"
            f"<td style='text-align:right'>{m(l.get('total'))}</td></tr>"
            for l in (receipt.get("lines") or [])
        )
        tax_rows = "".join(
            f"<tr><td style='color:#555'>{e(tb.get('name') or 'Tax')}</td>"
            f"<td style='text-align:right'>{m(tb.get('amount'))}</td></tr>"
            for tb in (receipt.get("tax_breakdown") or [])
        ) or f"<tr><td style='color:#555'>Tax</td><td style='text-align:right'>{m(receipt.get('tax'))}</td></tr>"
        tender_rows = "".join(
            f"<tr><td style='color:#555'>{e(tn.get('name') or '')}"
            + (f" •••• {e(tn.get('last4'))}" if tn.get("last4") else "")
            + f"</td><td style='text-align:right'>{m(tn.get('amount'))}</td></tr>"
            for tn in (receipt.get("tenders") or [])
        )
        return (
            "<div style=\"font-family:Arial,sans-serif;max-width:360px;color:#000\">"
            f"<div style='text-align:center'>{head}</div><hr/>"
            f"<div style='text-align:center;color:#555'>{e(receipt.get('name') or '')}</div><hr/>"
            f"<table style='width:100%;border-collapse:collapse'>{rows}</table><hr/>"
            "<table style='width:100%;border-collapse:collapse'>"
            f"<tr><td style='color:#555'>Subtotal</td><td style='text-align:right'>{m(receipt.get('subtotal'))}</td></tr>"
            f"{tax_rows}"
            f"<tr><td style='font-weight:700'>Total</td><td style='text-align:right;font-weight:700'>{m(receipt.get('rounded_total'))}</td></tr>"
            f"{tender_rows}"
            f"<tr><td style='color:#555'>Paid</td><td style='text-align:right'>{m(receipt.get('paid'))}</td></tr>"
            + (f"<tr><td style='color:#555'>Change</td><td style='text-align:right'>{m(receipt.get('change'))}</td></tr>" if receipt.get('change') else "")
            + "</table><hr/><div style='text-align:center;color:#555'>Thank you for your purchase!</div></div>"
        )

    async def refund_to_original(cls, original_uuid, session_id):
        """Refund everything still refundable on a completed sale back to its original
        tenders, then finalize. Refunds only the *remaining* quantity per line, so it
        composes with any prior partial refunds; if nothing is left it returns the latest
        refund's receipt (idempotent — a retried full refund never double-charges)."""
        original = await cls.filter(uuid=original_uuid, state="Done").first()
        if not original:
            raise MissingError("Completed sale not found.")
        if original.is_refund:
            raise UserError("A refund cannot itself be refunded.")

        await original.fetch_related("lines")
        already = await cls._refunded_qty_by_line(original)
        line_qtys = {}
        for line in original.lines or []:
            remaining = abs(line.qty or 0) - already.get(line.id, 0.0)
            if remaining > 1e-9:
                line_qtys[line.id] = remaining
        if not line_qtys:
            done = await cls.filter(refunded_sale=original.id, state="Done").order_by("id DESC").first()
            if done:
                return await done._receipt()
            raise UserError("Nothing left to refund on this sale.")

        session = await get_model("RegisterSession").filter(id=session_id).first()
        if not session:
            raise MissingError("Session not found.")
        return await cls._refund_core(original, session, line_qtys)

    async def refund_partial(cls, original_uuid, session_id, lines):
        """Refund selected lines/quantities of a completed sale. `lines` is a list of
        {"line_id", "qty"} (positive qty). Guards against refunding more of a line than
        was sold across all prior refunds; allocates the refund across the original
        tenders proportionally."""
        original = await cls.filter(uuid=original_uuid, state="Done").first()
        if not original:
            raise MissingError("Completed sale not found.")
        if original.is_refund:
            raise UserError("A refund cannot itself be refunded.")

        req = {int(line["line_id"]): abs(float(line.get("qty") or 0)) for line in (lines or []) if line.get("qty")}
        if not req:
            raise UserError("Select at least one line and quantity to refund.")

        await original.fetch_related("lines")
        orig_lines = {line.id: line for line in (original.lines or [])}
        already = await cls._refunded_qty_by_line(original)
        line_qtys = {}
        for lid, qty in req.items():
            ol = orig_lines.get(lid)
            if not ol:
                raise UserError("A selected line is not on this sale.")
            remaining = abs(ol.qty or 0) - already.get(lid, 0.0)
            if qty > remaining + 1e-9:
                raise UserError(
                    f"Cannot refund {qty:g} of '{ol.description}': only {remaining:g} left to refund."
                )
            line_qtys[lid] = qty

        session = await get_model("RegisterSession").filter(id=session_id).first()
        if not session:
            raise MissingError("Session not found.")
        return await cls._refund_core(original, session, line_qtys)

    async def _tax_breakdown(self):
        """Tax grouped by component label (e.g. CGST/SGST), mirroring an invoice's
        tax_breakdown so the POS receipt and display show the same split. Sums to
        tax_total (line + order discounts applied, same as the booked tax)."""
        await self.fetch_related("lines", "lines__taxes")
        Tax = get_model("Tax")
        order_disc = self.order_discount_pct or 0
        totals = {}
        order = []
        for line in self.lines or []:
            taxes = list(line.taxes or [])
            if not taxes:
                continue
            gross = (
                (line.qty or 0)
                * (line.unit_price or 0)
                * (1 - (line.discount or 0) / 100.0)
                * (1 - order_disc / 100.0)
            )
            result = await Tax.compute_tax(taxes, gross)
            for tl in result.get("lines", []):
                name = tl.get("label") or tl.get("tax")
                if name not in totals:
                    order.append(name)
                totals[name] = totals.get(name, 0.0) + (tl.get("amount") or 0)
        return [{"name": name, "amount": round_float(totals[name], rounding=self._round())} for name in order]

    async def _totals(self):
        return {
            "sale_id": self.id,
            "uuid": self.uuid,
            "name": self.name,
            "subtotal": float(self.subtotal or 0),
            "tax": float(self.tax_total or 0),
            "tax_breakdown": await self._tax_breakdown(),
            "total": float(self.total or 0),
            "rounded_total": float(self.rounded_total or 0),
        }

    async def _receipt(self):
        await self.fetch_related(
            "lines", "tenders", "tenders__tender_type", "tenders__transaction", "customer"
        )
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "subtotal": float(self.subtotal or 0),
            "tax": float(self.tax_total or 0),
            "tax_breakdown": await self._tax_breakdown(),
            "total": float(self.total or 0),
            "rounded_total": float(self.rounded_total or 0),
            "paid": float(self.paid or 0),
            "tips": float(self.tip_total or 0),
            "change": float(self.change_due or 0),
            "customer": self.customer.name if self.customer else None,
            "lines": [
                {
                    "description": l.description,
                    "qty": float(l.qty or 0),
                    "unit_price": float(l.unit_price or 0),
                    "total": float(l.total or 0),
                }
                for l in (self.lines or [])
            ],
            "tenders": [
                {
                    "name": t.tender_type.name if t.tender_type else "",
                    "kind": t.tender_type.kind if t.tender_type else None,
                    "is_cash": bool(t.tender_type.is_cash) if t.tender_type else False,
                    "amount": float(t.amount or 0),
                    "tip": float(t.tip or 0),
                    "brand": (t.transaction.payment_method_details or {}).get("brand") if t.transaction else None,
                    "last4": (t.transaction.payment_method_details or {}).get("last4") if t.transaction else None,
                }
                for t in (self.tenders or [])
            ],
        }

    async def action_invoice(self):
        """Issue a customer invoice for this sale (B2B, on request). The invoice books
        the revenue/tax; the session close then only settles the payment against the
        customer's receivable (so revenue isn't double-counted)."""
        await self.fetch_related(
            "invoice",
            "lines",
            "lines__taxes",
            "customer",
            "currency",
            "register",
            "register__invoice_journal",
            "register__sales_account",
        )
        if self.invoice:
            return self.invoice
        if not self.customer:
            raise UserError("A customer is required to invoice a sale.")
        journal = self.register.invoice_journal
        if not journal:
            raise UserError("Register has no invoice journal configured.")
        if not self.register.sales_account:
            raise UserError("Register has no sales account configured.")

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer_id,
            journal=journal.id,
            company=self.company_id,
            currency=self.currency_id,
            date=date.today(),
        )
        order_disc = self.order_discount_pct or 0.0
        line_cmds = []
        for line in self.lines or []:
            # Fold any order-level discount into the invoice line's discount %.
            eff = 100.0 * (1 - (1 - (line.discount or 0) / 100.0) * (1 - order_disc / 100.0))
            ld = {
                "product": line.product_variant_id,
                "description": line.description,
                "quantity": line.qty,
                "unit_price": line.unit_price,
                "discount": round(eff, 4),
                "account": self.register.sales_account.id,
            }
            if line.taxes:
                ld["taxes"] = [["L", t.id] for t in line.taxes]
            line_cmds.append(["C", ld])
        await doc.update(lines=line_cmds)
        await doc.post()
        await self.update(invoice=doc.id)
        return doc

    async def invoice_sale(cls, sale_uuid):
        """Issue (or fetch) the customer invoice for a completed sale and return
        print-ready tax-invoice data for the register (number, parties incl. tax IDs,
        line items, and the same per-component tax breakdown invoices show)."""
        sale = await cls.filter(uuid=sale_uuid, state="Done").first()
        if not sale:
            raise MissingError("Completed sale not found.")
        if sale.is_refund:
            raise UserError("A refund cannot be invoiced.")
        doc = await sale.action_invoice()
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        await doc.fetch_related("contact", "company", "currency", "lines", "lines__taxes")

        def _addr(party):
            return ", ".join(p for p in [party.street, party.city] if p) if party else None

        cust = doc.contact
        comp = doc.company
        cur = doc.currency
        return {
            "number": doc.number,
            "date": doc.date.isoformat() if doc.date else None,
            "currency": {
                "symbol": cur.symbol if cur else "",
                "rounding": float(cur.rounding) if cur and cur.rounding else 0.01,
            },
            "customer": {
                "name": cust.name if cust else None,
                "address": _addr(cust),
                "tax_number": cust.tax_number if cust else None,
            },
            "company": {
                "name": comp.name if comp else None,
                "address": _addr(comp),
                "tax_number": comp.tax_number if comp else None,
            },
            "lines": [
                {
                    "description": line.description,
                    "qty": float(line.quantity or 0),
                    "unit_price": float(line.unit_price or 0),
                    "subtotal": float(line.subtotal or 0),
                }
                for line in (doc.lines or [])
            ],
            "subtotal": float(doc.subtotal or 0),
            "tax": float(doc.total_tax or 0),
            "tax_breakdown": doc.tax_breakdown or [],
            "total": float(doc.total_amount or 0),
        }

    async def apply_order_discount(self, pct):
        """Apply an order-level discount %. Recomputes every line so per-line totals
        (and the close GL) reflect it."""
        await self.update(order_discount_pct=pct or 0.0)
        Line = get_model("PosSaleLine")
        for line in await Line.filter(sale=self.id).all():
            await line.update(discount=line.discount or 0.0)  # touch -> recompute calc_line
        return await get_model("PosSale").filter(id=self.id).first()

    async def apply_coupon(self, code):
        """Apply a discount Coupon by code as an order-level discount."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.filter(code=code).first()
        if not coupon:
            raise UserError(f"Coupon '{code}' not found.")
        if coupon.coupon_type != "Discount":
            raise UserError(f"Coupon '{code}' is not a discount coupon.")
        await self.fetch_related("customer", "lines")
        valid, reason = await coupon.is_valid(contact=self.customer)
        if not valid:
            raise UserError(f"Coupon '{code}' cannot be applied: {reason}")
        gross_total = sum((l.total or 0) for l in (self.lines or []))
        if coupon.discount_type == "Percentage":
            pct = coupon.discount_percentage or 0.0
        elif coupon.discount_type == "Fixed Amount":
            pct = ((coupon.discount_amount or 0.0) / gross_total * 100.0) if gross_total else 0.0
        else:
            raise UserError(f"Coupon discount type '{coupon.discount_type}' is not supported at POS.")
        await self.apply_order_discount(pct)
        await self.update(coupon=coupon.id)
        return await get_model("PosSale").filter(id=self.id).first()

    async def add_tender(self, tender_type, amount, coupon=None, offline_captured=False):
        return await get_model("PosTender").create(
            sale=self.id,
            tender_type=tender_type.id,
            amount=amount,
            currency=self.currency_id,
            coupon=coupon.id if coupon else None,
            offline_captured=offline_captured,
        )

    async def add_gift_card_sale(self, amount):
        """Add a line that sells a new gift card for `amount` (tax-free; a Coupon is
        created on finalize)."""
        return await get_model("PosSaleLine").create(
            sale=self.id,
            description="Gift Card",
            qty=1,
            unit_price=amount,
            currency=self.currency_id,
            creates_gift_card=True,
        )

    async def _resolve_lots(self, variant, stock_loc, qty):
        """Split a delivery of `qty` into [(lot, qty)] pairs. Lot/serial-tracked
        products draw FIFO from the lots on hand at the register's location (a POS
        can't ask the cashier to pick a lot per scan); untracked products return a
        single (None, qty)."""
        await variant.fetch_related("product")
        product = variant.product
        tracking = product.tracking if product else "None"
        if tracking not in ("Lot", "Serial"):
            return [(None, qty)]
        StockLevel = get_model("StockLevel")
        levels = (
            await StockLevel.filter(
                product_variant=variant.id,
                location=stock_loc.id,
            )
            .prefetch_related("lot")
            .order_by("id ASC")
            .all()
        )
        picks = []
        remaining = qty
        for lvl in levels:
            if not lvl.lot:
                continue
            avail = (lvl.quantity or 0) - (lvl.reserved_quantity or 0)
            if avail <= 0:
                continue
            take = avail if avail < remaining else remaining
            picks.append((lvl.lot, take))
            remaining -= take
            if remaining <= 1e-9:
                break
        if remaining > 1e-9:
            raise UserError(
                f"'{product.name}' is lot/serial tracked and the register has only "
                f"{round(qty - remaining, 3)} lotted unit(s) on hand (short by "
                f"{round(remaining, 3)}). Any unlotted stock can't be sold until lots "
                f"are assigned to it in inventory."
            )
        return picks

    async def action_finalize(self):
        """Validate payment, decrement stock for each line, mark Done. Idempotent: a
        Done sale is a no-op so a retried/synced finalize never double-books."""
        if self.state == "Done":
            return self
        await self.fetch_related("lines", "lines__product_variant", "tenders", "register", "currency")
        if not self.lines:
            raise UserError("Cannot finalize a sale with no lines.")
        rounding = self._round()
        # Only positive (money-in) sales can be underpaid; a refund pays money out.
        if (self.rounded_total or 0) >= 0 and round_float(
            (self.paid or 0) - (self.rounded_total or 0), rounding=rounding
        ) < 0:
            raise UserError(f"Sale {self.name} is underpaid: paid {self.paid}, due {self.rounded_total}.")

        TransferMove = get_model("TransferMove")
        stock_loc = await self.register.resolved_stock_location()
        await self.register.fetch_related("customer_location")
        cust_loc = self.register.customer_location
        for line in self.lines:
            if not line.product_variant:
                continue
            await line.product_variant.fetch_related("product")
            if line.product_variant.product and line.product_variant.product.track_inventory is False:
                continue
            qty = line.qty or 0
            if qty == 0:
                continue
            # Per-line sign handles returns/exchanges on one ticket:
            # qty > 0 -> sell (stock -> customer); qty < 0 -> return (customer -> stock).
            if qty > 0:
                await line.fetch_related("lot")
                # A lot the cashier picked at the register wins; otherwise draw FIFO.
                pairs = (
                    [(line.lot, qty)] if line.lot else await self._resolve_lots(line.product_variant, stock_loc, qty)
                )
                for lot, take in pairs:
                    await TransferMove.record(
                        product_variant=line.product_variant,
                        quantity=take,
                        source_location=stock_loc,
                        dest_location=cust_loc,
                        move_type="Delivery",
                        lot=lot,
                        origin=self.name,
                        # A register sells goods that are physically in hand, so the
                        # books may trail reality — allow the sale to drive stock negative.
                        allow_negative=True,
                    )
            else:
                # Return: goods come back into stock. Receipt with no source mirrors the
                # sale's Delivery (which had no real destination — the customer is a sink).
                await TransferMove.record(
                    product_variant=line.product_variant,
                    quantity=-qty,
                    dest_location=stock_loc,
                    move_type="Receipt",
                    origin=self.name,
                )

        # Gift-card tenders draw down the card balance (Usage transaction).
        await self.fetch_related("tenders", "tenders__tender_type", "tenders__coupon")
        CouponTransaction = get_model("CouponTransaction")
        for tender in self.tenders or []:
            tt = tender.tender_type
            if not (tt and tt.kind == "Gift Card" and tender.coupon):
                continue
            await tender.coupon.fetch_related("transactions")
            balance = (tender.coupon.initial_balance or 0) + sum(
                tx.amount or 0 for tx in (tender.coupon.transactions or [])
            )
            if (tender.amount or 0) > balance + 1e-9:
                raise UserError(f"Gift card {tender.coupon.code} balance {balance} is short of {tender.amount}.")
            await CouponTransaction.create(
                coupon=tender.coupon.id,
                transaction_type="Usage",
                amount=-(tender.amount or 0),
                description=f"POS {self.name}",
            )

        # Sell gift cards: a new Coupon per gift-card line (idempotent on the line link).
        Coupon = get_model("Coupon")
        for line in self.lines or []:
            if line.creates_gift_card and not line.gift_card_id:
                card = await Coupon.create(
                    code=f"GC-{uuid_lib.uuid4().hex[:10].upper()}",
                    coupon_type="Gift Card",
                    initial_balance=line.total or 0.0,
                    state="Active",
                    active=True,
                    currency=self.currency_id,
                    company=self.company_id,
                )
                await line.update(gift_card=card.id)

        # Loyalty: redeem points tendered, then earn on the net spend. The loyalty
        # tender itself posts to its journal (a loyalty/discount expense) in the close.
        await self.fetch_related("register", "register__loyalty_program")
        program = self.register.loyalty_program if self.register else None
        if program and self.customer_id:
            LoyaltyCard = get_model("LoyaltyCard")
            card = await LoyaltyCard.for_contact(self.customer_id, program)
            for tender in self.tenders or []:
                tt = tender.tender_type
                if tt and tt.kind == "Loyalty" and (tender.amount or 0) > 0:
                    await card.redeem(program.points_for_value(tender.amount), reference=f"POS {self.name}")
            earned = program.earned_for(self.subtotal or 0)
            if earned > 0:
                await card.earn(earned, reference=f"POS {self.name}")

        await self.update(state="Done")
        return self

    async def refund_from(cls, original, session=None, line_qtys=None):
        """Open a draft refund mirroring `original` with negated quantities.

        `line_qtys` (optional) maps an original line id -> the positive quantity to
        refund, for a partial/line-level refund (quantities are capped at the line's
        original qty); omit it to mirror the whole sale."""
        await original.fetch_related(
            "lines",
            "lines__taxes",
            "register",
            "currency",
            "session",
        )
        sess = session or original.session
        refund = await cls.create(
            register=original.register_id,
            session=sess.id,
            company=original.company_id,
            customer=original.customer_id,
            pricelist=original.pricelist_id,
            tax_rule=original.tax_rule_id,
            is_refund=True,
            refunded_sale=original.id,
        )
        Line = get_model("PosSaleLine")
        for line in original.lines or []:
            full_qty = abs(line.qty or 0)
            if line_qtys is not None:
                qty = min(abs(float(line_qtys.get(line.id, 0) or 0)), full_qty)
            else:
                qty = full_qty
            if qty == 0:
                continue
            await Line.create(
                sale=refund.id,
                product_variant=line.product_variant_id,
                description=line.description,
                qty=-qty,
                unit_price=line.unit_price,
                discount=line.discount,
                uom=line.uom_id,
                currency=refund.currency_id,
                taxes=[["L", t.id] for t in (line.taxes or [])],
                refunded_line=line.id,
            )
        return refund


class PosSaleLine(Model):
    _verbose_name = "Sale Line"

    sale = ManyToOne("PosSale", related_name="lines", required=True, on_delete="CASCADE", description="Sale")
    product_variant = ManyToOne(
        "ProductVariant", related_name="pos_sale_lines", on_delete="RESTRICT", description="Product"
    )
    description = Char(max_length=255, required=True, description="Description")
    qty = Float(default=1.0, description="Quantity")
    unit_price = Monetary(default=0.0, currency_field="currency", description="Unit Price")
    discount = Float(default=0.0, description="Discount %")
    uom = ManyToOne("UoM", related_name="pos_sale_lines", on_delete="SET NULL", description="UoM")
    currency = ManyToOne("Currency", related_name="pos_sale_lines", on_delete="SET NULL", description="Currency")
    taxes = ManyToMany("Tax", through="FkPosSaleLineTax", related_name="pos_sale_lines", description="Taxes")
    note = Char(max_length=255, description="Note")
    refunded_line = ManyToOne("PosSaleLine", related_name="refund_lines", on_delete="SET NULL", description="Refund Of")
    lot = ManyToOne("Lot", related_name="pos_sale_lines", on_delete="SET NULL", description="Lot/Serial")
    creates_gift_card = Boolean(default=False, description="Sells a Gift Card")
    gift_card = ManyToOne("Coupon", related_name="pos_sold_lines", on_delete="SET NULL", description="Gift Card Sold")

    subtotal = Monetary(calculate="calc_line", store=True, currency_field="currency", description="Net Subtotal")
    tax_amount = Monetary(calculate="calc_line", store=True, currency_field="currency", description="Tax")
    total = Monetary(calculate="calc_line", store=True, currency_field="currency", description="Total")

    # === Report fields (stored related, for pivot/chart analytics) ===
    cashier = ManyToOne(
        "User",
        related_name="pos_sale_lines_cashier",
        description="Cashier",
        related_field="sale__user",
        on_delete="SET NULL",
    )
    sale_contact = ManyToOne(
        "Contact",
        related_name="pos_sale_lines_contact",
        description="Customer",
        related_field="sale__customer",
        on_delete="SET NULL",
    )
    register = ManyToOne(
        "PosRegister",
        related_name="pos_sale_lines_register",
        description="Register",
        related_field="sale__register",
        on_delete="SET NULL",
    )
    product_category = ManyToOne(
        "ProductCategory",
        related_name="pos_sale_lines_category",
        description="Product Category",
        related_field="product_variant__product__category",
        on_delete="SET NULL",
    )
    sale_date = Datetime(
        description="Sale Date",
        related_field="sale__created_date",
    )
    sale_is_refund = Boolean(
        description="Is Refund",
        related_field="sale__is_refund",
    )

    @Model.calculate("qty", "unit_price", "discount", "taxes", "creates_gift_card", "sale__order_discount_pct")
    async def calc_line(self):
        """Net / tax / gross for the line, honoring price-included vs price-added taxes.
        The sale's order-level discount is applied here (on top of the line discount) so
        every per-line total — and thus the close GL aggregation — reflects it.
        A gift-card-sale line is tax-free (tax defers to redemption)."""
        await self.fetch_related("taxes", "currency", "sale")
        rounding = self.currency.rounding if self.currency else 0.01
        order_disc = (self.sale.order_discount_pct or 0) if self.sale else 0
        gross = (self.qty or 0) * (self.unit_price or 0) * (1 - (self.discount or 0) / 100.0) * (1 - order_disc / 100.0)
        taxes = [] if self.creates_gift_card else list(self.taxes or [])
        if not taxes:
            self.subtotal = round_float(gross, rounding=rounding)
            self.tax_amount = 0.0
            self.total = round_float(gross, rounding=rounding)
            return
        Tax = get_model("Tax")
        result = await Tax.compute_tax(taxes, gross, totals_only=True)
        tax_amount = result.get("total", 0.0) if isinstance(result, dict) else 0.0
        inclusive = any((t.computation_method == "Inclusive") for t in taxes)
        if inclusive:
            # unit_price already includes tax: gross IS the line total, net is backed out
            self.subtotal = round_float(gross - tax_amount, rounding=rounding)
            self.tax_amount = round_float(tax_amount, rounding=rounding)
            self.total = round_float(gross, rounding=rounding)
        else:
            self.subtotal = round_float(gross, rounding=rounding)
            self.tax_amount = round_float(tax_amount, rounding=rounding)
            self.total = round_float(gross + tax_amount, rounding=rounding)

    async def tax_distribution(self):
        """{account_id: tax_amount} for this line, for the shift-close GL aggregation."""
        await self.fetch_related("taxes", "sale")
        taxes = list(self.taxes or [])
        if not taxes:
            return {}
        order_disc = (self.sale.order_discount_pct or 0) if self.sale else 0
        gross = (self.qty or 0) * (self.unit_price or 0) * (1 - (self.discount or 0) / 100.0) * (1 - order_disc / 100.0)
        Tax = get_model("Tax")
        result = await Tax.compute_tax(taxes, gross)
        dist = {}
        for tl in result.get("lines", []) if isinstance(result, dict) else []:
            acct = tl.get("account")
            acct_id = acct.id if hasattr(acct, "id") else acct
            if acct_id is None:
                continue
            dist[acct_id] = dist.get(acct_id, 0.0) + (tl.get("amount") or 0.0)
        return dist


class PosTender(Model):
    """A payment applied to a sale, posting to its tender type's journal.

    Electronic tenders (Card/QR) carry the `transaction` that settled them — the
    `PaymentTransaction` keeps the gateway ref + brand/last4 and is what later
    reconciles against the provider's payout. `tip` is charged on top of `amount`
    (card), so `amount` is what counts toward the sale's due."""

    _verbose_name = "Tender"

    sale = ManyToOne("PosSale", related_name="tenders", required=True, on_delete="CASCADE", description="Sale")
    tender_type = ManyToOne(
        "PosTenderType", related_name="tenders", required=True, on_delete="RESTRICT", description="Tender Type"
    )
    amount = Monetary(default=0.0, currency_field="currency", description="Amount")
    tip = Monetary(default=0.0, currency_field="currency", description="Tip")
    currency = ManyToOne("Currency", related_name="pos_tenders", on_delete="SET NULL", description="Currency")
    coupon = ManyToOne("Coupon", related_name="pos_tenders", on_delete="SET NULL", description="Gift Card")
    transaction = ManyToOne(
        "PaymentTransaction",
        related_name="pos_tenders",
        on_delete="SET NULL",
        clone=False,
        description="Payment Transaction",
        hint="The electronic settlement (card terminal / QR) backing this tender.",
    )
    is_change = Boolean(default=False, description="Change Given", hint="A cash-out change leg, not a payment in.")
    offline_captured = Boolean(
        default=False,
        description="Captured Offline",
        hint="A card/QR tender taken out-of-band while offline (no live gateway) — needs reconciling against the terminal batch.",
    )
    offline_reconciled = Boolean(
        default=False,
        description="Reconciled",
        hint="The offline-captured tender has been matched against the terminal/bank batch.",
    )

    async def action_reconcile(self):
        """Mark this offline-captured tender as reconciled against the terminal batch."""
        if not self.offline_captured:
            raise UserError("Only offline-captured tenders need reconciling.")
        await self.update(offline_reconciled=True)

    async def action_unreconcile(self):
        """Reopen a reconciled offline tender (e.g. matched in error)."""
        await self.update(offline_reconciled=False)
