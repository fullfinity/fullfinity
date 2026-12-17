# SPDX-License-Identifier: Apache-2.0
import uuid as uuid_lib
from datetime import date, datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float, round_money


class PosSale(Model):
    """A point-of-sale transaction (ticket). Built flat in `Draft`, then finalized:
    tenders must cover the total, stock is decremented, and the sale becomes `Done`.

    `uuid` is the idempotency key — set once on the client so a retried finalize
    (online or after offline sync) never double-books stock.
    """

    _verbose_name = "Sale"
    _name_field = "name"
    _track = True

    # Once finalized (Done), a sale is a committed financial record and is frozen against
    # edits — EXCEPT the fields the post-finalize flows legitimately write:
    #   - state: the Done transition itself must be allowed through.
    #   - over_credit_limit: commit_on_print() sets this AFTER action_finalize() marks the
    #     sale Done (a print-before-payment sale committed past the customer's credit limit),
    #     and that write is NOT elevate-wrapped, so it must stay writable.
    # (`invoice` is written by action_invoice() only while the sale is still Draft and inside
    #  `with elevate():`, so it needs no exclusion. Reconciliation fields live on PosTender,
    #  not on the sale. All amount/paid/tax fields are computed → auto-excluded.)
    _controlled_edits = [{
        # A Done sale's lines are final. Its tenders are not: a print-before-payment sale is
        # Done before it is paid (`settle_committed` adds them), and reconciliation writes on
        # them later — so the collection is exempt, and the rows under it stay open.
        "rows": True,
        "exclusions": ["state", "over_credit_limit", "tenders"],
        "condition": "Q(state='Done')",
    }]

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
    # Defaults to the company's own base currency — the amounts on this record are
    # held in it, and a blank leaves every Monetary here with no currency to render
    # or convert against. A caller that means another currency simply passes one.
    currency = ManyToOne(
        "Currency",
        related_name="pos_sales",
        on_delete="SET NULL",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )
    customer = ManyToOne(
        "Contact",
        related_name="pos_sales",
        on_delete="SET NULL",
        description="Customer",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    user = ManyToOne(
        "User",
        related_name="pos_sales",
        on_delete="SET NULL",
        default=lambda self: get_current_user(self),
        description="Cashier",
        filter="Q(groups__identifier='core_internal')",
    )
    pricelist = ManyToOne("Pricelist", related_name="pos_sales", on_delete="SET NULL", description="Pricelist")
    tax_rule = ManyToOne("TaxRule", related_name="pos_sales", on_delete="SET NULL", description="Tax Rule")

    # A refund is its own sale (`is_refund`, pointing back through `refunded_sale`); the
    # original stays Done — every close, report and refund window counts Done sales, and a
    # refunded original still happened. "Has been refunded" is `refunds`, not a state.
    state = Selection(
        choices=["Draft", "Done"],
        default="Draft",
        max_length=10,
        clone=False,
        description="Status",
    )
    order_discount_pct = Float(default=0.0, description="Order Discount %")
    is_refund = Boolean(default=False, description="Is Refund")
    refunded_sale = ManyToOne("PosSale", related_name="refunds", on_delete="SET NULL", description="Refund Of")
    invoice = ManyToOne(
        "FinancialDocument", related_name="pos_sales", on_delete="SET NULL", clone=False, description="Invoice"
    )
    # Set when a print-before-payment sale was committed past the customer's credit limit — an
    # offline delivery (goods already gone, can't be rejected) or a deliberate override. Flags
    # it for credit-control review.
    over_credit_limit = Boolean(default=False, description="Over Credit Limit")

    # Written by the register, read in the back office: a line added here would carry no
    # pricing or tax, a tender no journal posting.
    lines = OneToMany("PosSaleLine", related_name="sale", description="Lines", clone=True, readonly=True)
    tenders = OneToMany("PosTender", related_name="sale", description="Tenders", readonly=True)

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

    @Model.calculate("lines", "lines__subtotal", "lines__tax_amount", "lines__total", "currency", "register")
    async def calc_amounts(self):
        await self._recompute_sale_amounts()

    async def _recompute_sale_amounts(self):
        """Core total computation, split out so add-ons (the promotions bridge) can
        re-declare `calc_amounts`' dependency set and feed extra document-level
        discounts through `get_additional_discounts()` — the base carries no promotion
        awareness, and a stored field it does not declare will not retrigger it."""
        await self.fetch_related("lines", "register", "register__cash_rounding", "currency")
        for record in self:
            lines = record.lines or []
            record.subtotal = round_float(sum(l.subtotal for l in lines), rounding=record._round())
            record.tax_total = round_float(sum(l.tax_amount for l in lines), rounding=record._round())
            # Document-level discounts (promotions) contributed by add-ons.
            extra = await record.get_additional_discounts()
            record.total = round_float(
                record.subtotal + record.tax_total - extra, rounding=record._round()
            )
            rounding = record.register.cash_rounding if record.register else None
            record.rounded_total = rounding.round_amount(record.total) if rounding else record.total
            record.rounding_diff = round_float(record.rounded_total - record.total, rounding=record._round())

    @Model.calculate("tenders", "tenders__amount", "tenders__tip", "rounded_total", "currency")
    async def calc_paid(self):
        # `paid` is what settles the goods due (tips are charged on top, tracked
        # separately) — so underpayment and change are computed on amounts only.
        for record in self:
            tenders = record.tenders or []
            record.paid = round_float(sum(t.amount for t in tenders), rounding=record._round())
            record.tip_total = round_float(sum(t.tip for t in tenders), rounding=record._round())
            record.change_due = round_float(max(0.0, record.paid - record.rounded_total), rounding=record._round())

    def _round(self):
        return self.currency.rounding if self.currency else 0.01

    async def create(cls, records):
        Company = get_model("Company")
        for rec in records:
            if not rec.get("uuid"):
                rec["uuid"] = uuid_lib.uuid4().hex
            if not rec.get("currency") and rec.get("company"):
                company = rec["company"]
                cid = company if isinstance(company, (int, str)) else company.id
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
        """Human reference: <register code>-<n on this register>.

        Counted per REGISTER, not per shift. Per shift, every shift started again at
        <code>-00001, so the same receipt number was printed every day — and the register's
        History search ("by receipt #") answered a customer's receipt with one sale per day
        the till had been open."""
        await self.fetch_related("register")
        code = self.register.code if self.register else "POS"
        n = await get_model("PosSale").filter(register=self.register_id).count()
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

    async def resolve_pricelist(self):
        """The pricelist this sale is rung at, and whether the customer's own applied.

        A pricelist on a contact is an explicit statement that this customer pays these
        prices, and every other channel honours it — quote, order, invoice, storefront.
        There is no setting asking whether the till should too: that would be re-asking a
        question the customer record already answers, and it is what made the same
        customer pay one price on a quote and another at the counter.

        A shelf label promises a price to the general public, and the general public is
        the walk-in — who has no pricelist and is unaffected.

        Returns `(pricelist, from_customer)`. Falls back to the register's whenever the
        customer has none, so a walk-in always has a price.
        """
        await self.fetch_related("register", "pricelist", "customer")
        if not self.customer:
            return self.pricelist, False
        customer_pricelist = await self.customer.get_customer_pricelist()
        if not customer_pricelist:
            return self.pricelist, False
        return customer_pricelist, True

    async def apply_customer_pricing(self):
        """Reprice the lines against the customer's pricelist, if one applies.

        Only the server can do this: the till downloaded ONE catalogue, and the account
        customer's prices are not derivable from it — a rule carries scope, a UoM, a date
        window and possibly a formula chaining off another pricelist. Which is why the
        register asks rather than mirroring the engine, and says so when it cannot ask.
        """
        pricelist, from_customer = await self.resolve_pricelist()
        if not from_customer or not pricelist:
            return False

        await self.update(pricelist=pricelist.id)
        if pricelist.currency_id:
            await self.update(currency=pricelist.currency_id)

        await self.fetch_related("lines", "lines__product_variant")
        for line in self.lines or []:
            variant = line.product_variant
            if not variant:
                continue
            await variant.fetch_related("product", "product__uom")
            product = variant.product
            price = await pricelist.get_product_price(
                variant, line.qty or 1.0, None, self.customer,
                product.uom if product else None, company_id=self.company_id,
            )
            await line.update(unit_price=price, currency=pricelist.currency_id)
        return True

    async def add_line(
        self, product_variant, qty=1.0, unit_price=None, discount=0.0, lot=None,
        no_variant_values=None, custom_values=None,
    ):
        """Convenience: add a line, pricing it from the sale's pricelist when no price is given.
        `lot` (a Lot id) pins the line to a specific lot/serial chosen at the register.

        `no_variant_values` / `custom_values` are the choices that define no variant — a
        gift wrap, an engraving and its text. They are named on the line's description and
        their surcharge is added to the unit price, the same way an order line treats them.
        """
        await self.fetch_related("pricelist", "tax_rule")
        await product_variant.fetch_related("product", "product__uom", "product__sale_taxes")
        product = product_variant.product

        # WHAT THE TILL CHARGED wins. The register prices offline and sends the figure the
        # drawer was balanced against — options included — so a price handed in is final.
        # Only a price derived here has the options folded into it; adding them to a given
        # one charges the customer for the gift wrap twice, on the receipt they already
        # paid against.
        price_was_given = unit_price is not None
        if not price_was_given:
            if self.pricelist:
                unit_price = await self.pricelist.get_product_price(product_variant, qty, None, None, product.uom)
            else:
                unit_price = await product_variant.get_sale_price()
        taxes = await get_model("TaxRule").line_taxes(product_variant, "Sale", self.tax_rule)

        AttributeValue = get_model("ProductAttributeValue")
        option_ids = [v if isinstance(v, (int, str)) else v.id for v in (no_variant_values or [])]
        custom = dict(custom_values or {})
        option_extra = await AttributeValue.surcharge_of(option_ids)
        if option_extra and not price_was_given:
            unit_price = (unit_price or 0.0) + option_extra

        # The variant names its own values; these are the ones only the line knows.
        await product_variant.get_display_name()
        description = await AttributeValue.extend_name(
            product_variant.display_name or product.name, option_ids, custom,
        )

        line = await get_model("PosSaleLine").create(
            sale=self.id,
            product_variant=product_variant.id,
            description=description,
            qty=qty,
            unit_price=unit_price,
            discount=discount,
            uom=product.uom.id if product.uom else None,
            currency=self.currency_id,
            taxes=[["link", t.id] for t in taxes],
            lot=lot,
            no_variant_values=[["link", vid] for vid in option_ids],
            custom_values=custom,
            option_price_extra=option_extra,
        )
        return line

    @Model.client_callable
    async def checkout(
        cls, register_id, session_id, lines, tenders, customer_id=None, order_discount_pct=0.0,
        sale_uuid=None, document_discount=None,
    ):
        """One call from the register UI: build the sale, pay it, finalize. Idempotent
        on sale_uuid — a retried/synced submit returns the same receipt, never re-books.

        `document_discount` is what the TILL granted — the figure the drawer was balanced
        against. It is honoured rather than recomputed, because this call also carries
        sales that were rung offline and forwarded later: pricing those against today's
        promotions books a total the customer never paid and leaves the tenders exceeding
        it. `None` — an older client that cannot say — falls back to pricing here."""
        if sale_uuid:
            existing = await cls.filter(uuid=sale_uuid).first()
            if existing and existing.state == "Done":
                return await existing._receipt()
        register = await get_model("PosRegister").filter(id=register_id).first()
        session = await get_model("RegisterSession").filter(id=session_id).first()
        if not register or not session:
            raise MissingError("Register or session not found.")
        # Checked on the INCOMING customer, before `start` — which stamps the register's
        # `default_customer` when none is given and would otherwise satisfy the requirement
        # silently, with a customer the cashier never chose. Placed after the idempotency
        # check above so a sale that is already Done still returns its receipt on a retry.
        await cls._assert_customer_if_required(register, customer_id)
        customer = await get_model("Contact").filter(id=customer_id).first() if customer_id else None
        sale = await cls.start(register, session, customer=customer)
        if sale_uuid:
            await sale.update(uuid=sale_uuid)
        Variant = get_model("ProductVariant")
        # Each line's share of the document discount, as the TILL taxed it — keyed by
        # the line it lands on. Absent from an older till, which sends only the amount.
        shares = {}
        for ln in lines or []:
            variant = await Variant.filter(id=ln.get("variant_id")).first()
            if not variant:
                continue
            line = await sale.add_line(
                variant,
                qty=ln.get("qty", 1),
                unit_price=ln.get("unit_price"),
                discount=ln.get("discount", 0.0),
                lot=ln.get("lot_id"),
                no_variant_values=ln.get("option_ids"),
                custom_values=ln.get("custom_values"),
            )
            if ln.get("document_discount") is not None:
                shares[line.id] = float(ln.get("document_discount") or 0.0)
        if order_discount_pct:
            sale = await sale.apply_order_discount(order_discount_pct)
        TenderType = get_model("PosTenderType")
        for t in tenders or []:
            tt = await TenderType.filter(id=t.get("tender_type_id")).first()
            if not tt:
                continue
            await sale._add_tender_from_payload(tt, t)
        sale = await cls.filter(id=sale.id).first()
        if document_discount is None:
            await sale.apply_document_discounts()
        else:
            await sale.record_document_discount(float(document_discount), shares=shares or None)
        sale = await cls.filter(id=sale.id).first()
        await sale.action_finalize()
        return await sale._receipt()

    async def apply_document_discounts(self):
        """Seam: price any document-level discount an add-on owns (promotions, coupons)
        onto this sale and RECORD it. Base does nothing — the promotions bridge overrides
        it. Called once, where the sale is priced, so what the till shows and what the
        books keep are the same number."""
        return None

    async def record_document_discount(self, amount: float, shares=None):
        """Seam: store a document-level discount the till already decided — `shares`
        being how the till spread it over the lines, {line id: amount}. Base does
        nothing — the promotions bridge holds the field it goes in."""
        return None

    async def set_document_discount_shares(self, shares: dict):
        """Write each line's share of the document discount ({line id: amount}); a line
        left out carries none. Its tax follows (PosSaleLine.calc_line)."""
        await self.fetch_related("lines")
        for line in self.lines or []:
            share = float(shares.get(line.id) or 0.0)
            if abs(line.document_discount - share) > 1e-9:
                await line.update(document_discount=share)

    @Model.client_callable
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
                    variant,
                    qty=ln.get("qty", 1),
                    unit_price=ln.get("unit_price"),
                    discount=ln.get("discount", 0.0),
                    lot=ln.get("lot_id"),
                    no_variant_values=ln.get("option_ids"),
                    custom_values=ln.get("custom_values"),
                )
        await sale.apply_order_discount(order_discount_pct or 0.0)
        sale = await cls.filter(id=sale.id).first()
        # Account pricing FIRST: a promotion is a reduction off the price actually being
        # charged, so working it out against shelf prices the customer is not paying would
        # discount the wrong figure.
        await sale.apply_customer_pricing()
        sale = await cls.filter(id=sale.id).first()
        # The quote is where a sale is priced, so it is where promotions are worked out.
        await sale.apply_document_discounts()
        sale = await cls.filter(id=sale.id).first()
        return await sale._totals()

    @Model.client_callable
    async def pay(cls, sale_uuid, tenders):
        """Add tenders to a quoted draft and finalize it -> receipt. Idempotent."""
        sale = await cls.filter(uuid=sale_uuid).first()
        if not sale:
            raise MissingError("Sale not found.")
        if sale.state == "Done":
            return await sale._receipt()
        TenderType = get_model("PosTenderType")
        for t in tenders or []:
            tt = await TenderType.filter(id=t.get("tender_type_id")).first()
            if not tt:
                continue
            await sale._add_tender_from_payload(tt, t)
        sale = await cls.filter(id=sale.id).first()
        await sale.action_finalize()
        return await sale._receipt()

    @Model.client_callable
    async def invoice_on_account(cls, register_id, session_id, lines, customer_id, sale_uuid=None):
        """Settle a sale on the customer's account: build it, raise a customer invoice with
        the customer's payment terms (due date), and finalize with NO tender — the invoice is
        the settlement (open AR the customer pays later in accounting). Returns the invoice
        document + its print report so the register can print/email it in the contact's
        language. Online-only (mints a numbered, posted invoice)."""
        if not customer_id:
            raise UserError("Select a customer to invoice on account.")
        # The setting is the company's credit POLICY, not a display preference: hiding the
        # register's button while the server still invoiced let the API, an integration or
        # a stale register extend credit the company had switched off. Per the REGISTER's
        # company, because the setting is company-scoped.
        register = await get_model("PosRegister").filter(id=register_id).first()
        allowed = await get_model("Configuration").get_config(
            "pos_allow_on_account", register.company_id if register else None
        )
        if not allowed:
            raise UserError(t(
                "On-account sales are switched off. Turn on Allow On-Account Sales in "
                "Point of Sale → Setup to bill a sale to the customer."
            ))
        await cls.quote(
            register_id=register_id, session_id=session_id, lines=lines,
            customer_id=customer_id, sale_uuid=sale_uuid,
        )
        sale = await cls.filter(uuid=sale_uuid).first()
        if not sale:
            raise MissingError("Sale not found.")
        if sale.state == "Done":
            await sale.fetch_related("invoice")
            doc = sale.invoice
        else:
            # On-account extends credit — block if it would breach the customer's credit limit
            # (or they're on hold). Applies to any register, not just delivery ones.
            credit = await cls._check_credit(customer_id, sale.total)
            if credit and (credit["exceeded"] or credit["on_hold"]):
                raise UserError(credit["message"] or "Customer is over their credit limit.")
            doc = await sale.action_invoice()   # books revenue + open AR, applies terms
            await sale.action_finalize()        # decrements stock, marks Done (no tender needed)
        report = await get_model("ReportAction").filter(identifier="financial_document_print").first()
        return {
            "name": sale.name,
            "invoice_id": doc.id if doc else None,
            "invoice_number": doc.number if doc else None,
            "report_id": report.id if report else None,
            "contact_id": sale.customer_id,
        }

    async def _assert_customer_if_required(cls, register, customer_id):
        """Refuse an anonymous sale where the company requires every sale to name a customer.

        The register already blocks this at the till, so this is the backstop for the paths a
        UI cannot cover: the generic API, an integration, and a sale rung offline and
        forwarded later. Reads the setting per the REGISTER's company, because the toggle is
        company-scoped and a sale belongs to the company that raised it.

        A sale queued offline *before* the toggle was turned on will be refused when it syncs
        and land in the register's failed queue rather than booking silently against nobody —
        visible, and recoverable by turning the setting off long enough to flush.
        """
        if not register:
            return
        required = await get_model("Configuration").get_config("pos_require_customer", register.company_id)
        if required and not customer_id:
            raise UserError(t("This register requires a customer on every sale. Select a customer first."))

    async def _check_credit(cls, customer_id, amount):
        """The customer's credit check for `amount` (a dict: exceeded/on_hold/message/…), or
        None if there's no customer. Uses the live receivable balance (Contact.check_credit_limit)."""
        customer = await get_model("Contact").filter(id=customer_id).first()
        if not customer:
            return None
        return await customer.check_credit_limit(float(amount or 0))

    @Model.client_callable
    async def commit_on_print(cls, register_id, session_id, lines, customer_id, order_discount_pct=0.0, sale_uuid=None, committed_date=None, force=False):
        """Commit-then-collect (print-before-payment) checkout, for a register with
        `print_before_payment`. Build the sale, INVOICE it (books revenue + open AR at the
        customer's terms) and FINALIZE it (stock delivered, Done) — all BEFORE any payment — so
        the receipt handed over reflects a recorded, on-the-books transaction. Payment is taken
        afterwards: cash via `settle_committed` (credited to the receivable at session close), or
        left on account (the invoice simply stays open). A customer is required — the receivable
        must have an owner. Returns the till receipt (what the customer verifies goods against),
        NOT the invoice PDF. Idempotent per `sale_uuid`.

        `committed_date` (ISO 8601) is the time the receipt PRINTED — set when an offline route
        commit syncs later, so the invoice books revenue to the DELIVERY date, not the sync date.
        Online commits omit it (defaults to today)."""
        if not customer_id:
            raise UserError("Select a customer — print-before-payment records the sale as a receivable, which needs a customer.")
        inv_date = None
        if committed_date:
            try:
                # A bare date is the day itself; a moment (the register sends one, in UTC) is
                # booked on the COMPANY's day of it — its UTC date is the neighbouring day's
                # books for a few hours either side of midnight.
                inv_date = date.fromisoformat(committed_date)
            except (ValueError, TypeError):
                try:
                    printed = datetime.fromisoformat(committed_date)
                except (ValueError, TypeError):
                    printed = None  # malformed timestamp → fall back to today (invoice still books)
                if printed is not None:
                    register = await get_model("PosRegister").filter(id=register_id).first()
                    inv_date = await company_date(printed, register.company_id if register else None)
        await cls.quote(
            register_id=register_id, session_id=session_id, lines=lines,
            customer_id=customer_id, order_discount_pct=order_discount_pct, sale_uuid=sale_uuid,
        )
        sale = await cls.filter(uuid=sale_uuid).first()
        if not sale:
            raise MissingError("Sale not found.")
        if sale.state != "Done":
            # Credit check. Online real-time commit over the limit is BLOCKED (the rep resolves
            # it — collect on open invoices, or a raised limit — or retries with force). An
            # OFFLINE commit (committed_date set) or a forced one proceeds but is FLAGGED: the
            # goods already left the van, so we record + flag for review rather than reject.
            credit = await cls._check_credit(customer_id, sale.total)
            over = bool(credit and (credit["exceeded"] or credit["on_hold"]))
            if over and not force and not committed_date:
                raise UserError(credit["message"] or "Customer is over their credit limit.")
            await sale.action_invoice(invoice_date=inv_date)  # books revenue + open AR at the delivery date
            await sale.action_finalize()  # decrements stock, marks Done (invoice-backed → no tender needed)
            if over:
                await sale.update(over_credit_limit=True)
            sale = await cls.filter(id=sale.id).first()
        return await sale._receipt()

    @Model.client_callable
    async def settle_committed(cls, sale_uuid, tenders):
        """Record payment against an already-committed print-before-payment sale (Done +
        invoiced): add the tenders collected on delivery. Revenue + AR were booked when the sale
        was invoiced at print, so session close credits these tenders to the customer's
        receivable, not revenue. Leaving a sale on account = never calling this (the invoice
        stays open). Idempotent: a fully-settled sale is a no-op (safe to retry)."""
        sale = await cls.filter(uuid=sale_uuid).first()
        if not sale:
            raise MissingError("Sale not found.")
        if sale.state != "Done":
            raise UserError("This sale hasn't been committed yet — print it first.")
        await sale.fetch_related("currency")
        await sale.fetch_related("currency")
        if round_float(sale.paid - sale.rounded_total, rounding=sale._round()) >= 0:
            return await sale._receipt()  # already fully paid — idempotent retry
        TenderType = get_model("PosTenderType")
        for t in tenders or []:
            tt = await TenderType.filter(id=t.get("tender_type_id")).first()
            if not tt:
                continue
            await sale._add_tender_from_payload(tt, t)
        return await sale._receipt()

    @Model.client_callable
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
            raise UserError(t("Tender '{name}' has no payment provider configured.", name=tt.name))
        # The reader belongs to this till (the register↔tender link), not the tender.
        reader = await cls._terminal_reader(sale.register_id, tt.id)
        if not reader:
            raise UserError(t("Tender '{name}' has no card reader configured for this register.", name=tt.name))

        amount = float(amount or 0)
        tip = float(tip or 0)
        PaymentTransaction = get_model("PaymentTransaction")
        # Idempotency: a retried press (same collect_ref) returns the first result.
        if collect_ref:
            with elevate():
                prior = await PaymentTransaction.filter(reference=collect_ref).first()
            if prior:
                return await cls._terminal_result(prior)
        # _round() reads the sale's currency and cannot await it — a page leaves a
        # relation lazy where the Model path happened to have it in the identity map.
        await sale.fetch_related("currency")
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

    @Model.client_callable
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
            raise UserError(t("Tender '{name}' has no payment provider configured.", name=tt.name))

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
            # Force the QR presentation regardless of the provider's WEB integration type
            # (a provider can do Checkout on the web and QR at the POS from one integration).
            result = await txn.initiate_payment(integration_type="QR Code") or {}
        return {
            "status": "pending",
            "transaction_reference": txn.reference,
            "qr_data": result.get("qr_data"),
            "qr_image_url": result.get("qr_image_url"),
        }

    @Model.client_callable
    async def collect_scan(cls, sale_uuid, tender_type_id, amount, code, collect_ref=None):
        """Charge a customer-presented code (consumer-presented QR / CPM).

        The mirror image of `collect_qr`. There the till DISPLAYS a dynamic QR and the
        customer scans it; here the CUSTOMER displays a rotating token from their wallet and
        the till scans it, submits it, and polls for approval. That is a different handshake,
        not a variation of one — which is why it is its own tender flow rather than a flag on
        the QR one. It is the dominant in-store flow wherever Alipay and WeChat Pay are.

        The scanned token goes to the provider in `pending_action_data`; the SDK lives in the
        integration and the register never imports it, exactly as for card and dynamic QR.
        Poll `terminal_status` for the outcome. Online-only: the token is short-lived and only
        the provider can say whether it was honoured.
        """
        sale = await cls.filter(uuid=sale_uuid).first()
        if not sale:
            raise MissingError("Sale not found. Quote the cart before collecting payment.")
        if sale.state == "Done":
            return {"status": "captured", "already": True}

        token = (code or "").strip()
        if not token:
            raise UserError(t("Scan the customer's payment code to take this payment."))

        tt = await get_model("PosTenderType").filter(id=tender_type_id).first()
        if not tt:
            raise MissingError("Tender type not found.")
        await tt.fetch_related("integration")
        if not tt.integration:
            raise UserError(t("Tender '{name}' has no payment provider configured.", name=tt.name))

        amount = float(amount or 0)
        PaymentTransaction = get_model("PaymentTransaction")
        # Idempotency: a re-scan of the same code (same collect_ref) must not charge twice.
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
                # What separates this from a dynamic-QR collection: the provider charges
                # THIS token rather than minting one for the customer to scan.
                "pos_customer_code": token,
            },
        }
        if collect_ref:
            vals["reference"] = collect_ref
        with elevate():
            txn = await PaymentTransaction.create(**vals)
            result = await txn.initiate_payment(integration_type="QR Code") or {}
        return {
            "status": "pending",
            "transaction_reference": txn.reference,
            "message": result.get("message"),
        }

    @Model.client_callable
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

    @Model.client_callable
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

    async def _terminal_reader(cls, register_id, tender_type_id=None):
        """The card reader configured on a register.

        One reader per till, so the tender no longer selects it — the argument is kept so
        existing callers need no change, and ignored.
        """
        register = await get_model("PosRegister").filter(id=register_id).first()
        return register.terminal_reference if register else None

    async def return_window_days(cls, company_id=None):
        """The POS return window in days for a company. Unset ⇒ the field default (15 —
        get_config doesn't inject a company-scoped field's default, so apply it here); an
        explicit 0 ⇒ no limit. Returns an int, where 0 means unlimited."""
        Configuration = get_model("Configuration")
        days = await Configuration.get_config("pos_return_window_days", company_id)
        if days is None:
            days = Configuration._fields["pos_return_window_days"].default
        return int(days or 0)

    async def _sale_row(cls, sale, window_days):
        """One picker row for a completed sale: refund state + whether it's still within
        the return window. `window_days <= 0` means no limit (always in-window)."""
        await sale.fetch_related("customer", "register", "lines")
        # Refunded means NOTHING is left to refund — not that some refund exists. Keyed on
        # the mere existence of one, a sale returned one item of three showed "Refunded" and
        # lost its Refund button, so the other two could never be returned at the register.
        refunded = False
        if not sale.is_refund:
            already = await cls._refunded_qty_by_line(sale)
            refunded = bool(already) and all(
                abs(line.qty) - already.get(line.id, 0.0) <= 1e-9 for line in (sale.lines or [])
            )
        within = (window_days <= 0) or (
            sale.created_date is not None and (utc_now() - sale.created_date).days <= window_days
        )
        return {
            "uuid": sale.uuid,
            "name": sale.name,
            "total": float(sale.rounded_total),
            "customer": sale.customer.name if sale.customer else None,
            "register": sale.register.name if sale.register else None,
            "date": sale.created_date.isoformat() if sale.created_date else None,
            "is_refund": bool(sale.is_refund),
            "refunded": bool(refunded),
            "within_window": bool(within),
        }

    @Model.client_callable
    async def recent_history(cls, limit=50):
        """Recent completed sales company-wide within the return window, for the History
        screen's default view (blank search). Not session-scoped — a return is processed at
        any register/shift — and bounded to the refundable window so the list stays relevant
        (older sales are still reachable via search). Company isolation is automatic on the
        stored `company` field."""
        window = await cls.return_window_days()
        q = cls.filter(state="Done")
        if window > 0:
            q = q.filter(created_date__gte=utc_now() - timedelta(days=window))
        sales = await q.order_by("id DESC").all()
        return [await cls._sale_row(s, window) for s in sales[:limit]]

    @Model.client_callable
    async def recent_sales(cls, session_id, limit=50):
        """Completed sales in a session, for the register's refund picker (the fast default —
        immediate returns rung up on the same shift)."""
        session = await get_model("RegisterSession").filter(id=session_id).first()
        window = await cls.return_window_days(session.company_id if session else None)
        sales = await cls.filter(session=session_id, state="Done").order_by("id DESC").all()
        return [await cls._sale_row(s, window) for s in sales[:limit]]

    @Model.client_callable
    async def search_sales(cls, query, limit=50):
        """Company-wide search of completed sales for the refund picker — by receipt number
        (name) or customer name — so any past sale can be looked up and refunded, not just the
        current session's. Company isolation is enforced automatically by the ORM on the stored
        `company` field. Each row carries a `within_window` flag so the UI can gate old sales."""
        q = (query or "").strip()
        if not q:
            return []
        window = await cls.return_window_days()
        sales = (
            await cls.filter(
                Q(state="Done"),
                Q(is_refund=False),
                Q(name__icontains=q) | Q(customer__name__icontains=q),
            )
            .order_by("id DESC")
            .all()
        )
        return [await cls._sale_row(s, window) for s in sales[:limit]]

    @Model.client_callable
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
            sold = abs(line.qty)
            remaining = sold - already.get(line.id, 0.0)
            if remaining <= 1e-9:
                continue
            out.append(
                {
                    "line_id": line.id,
                    "description": line.description,
                    "sold_qty": sold,
                    "refundable_qty": round(remaining, 6),
                    "unit_price": float(line.unit_price),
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
                    out[rl.refunded_line_id] = out.get(rl.refunded_line_id, 0.0) + abs(rl.qty)
        return out

    async def _refund_core(cls, original, session, line_qtys):
        """Build a refund for the given per-line quantities, push the money back across the
        original tenders proportionally (each card/QR leg on its provider, cash from the
        drawer), finalize (stock returns, the close GL reverses), and return the receipt."""
        refund = await cls.refund_from(original, session=session, line_qtys=line_qtys)
        refund = await cls.filter(id=refund.id).first()
        refund_amount = abs(float(refund.rounded_total))
        if refund_amount == 0:
            raise UserError("Nothing to refund.")

        await original.fetch_related(
            "tenders", "tenders__tender_type", "tenders__tender_type__integration", "tenders__transaction"
        )
        orig_total = abs(float(original.rounded_total)) or refund_amount
        await refund.fetch_related("currency")
        currency = refund.currency  # every leg is stated to its step (a dinar's fils), half up
        PosTender = get_model("PosTender")
        tenders = [t for t in (original.tenders or []) if (t.amount) and t.tender_type]
        allocated = 0.0
        for i, tender in enumerate(tenders):
            tt = tender.tender_type
            # Proportional share of the refund; the last leg absorbs the rounding remainder
            # so the legs sum exactly to the refund amount.
            if i == len(tenders) - 1:
                share = round_money(refund_amount - allocated, currency)
            else:
                share = round_money(refund_amount * (float(tender.amount) / orig_total), currency)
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
                            error_message = result.get("error_message") or "unknown error"
                            raise UserError(
                                t("Card refund failed for {name}: {error_message}.", name=tt.name, error_message=error_message)
                            )
                        # Mark the transaction refunded only once its whole amount is back.
                        if share >= round_money(float(tender.amount), currency):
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

    @Model.client_callable
    async def receipt_for(cls, sale_uuid):
        """Re-fetch a completed sale's receipt data, for reprinting from past sales."""
        sale = await cls.filter(uuid=sale_uuid, state="Done").first()
        if not sale:
            raise MissingError("Completed sale not found.")
        return await sale._receipt()

    @Model.client_callable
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
            layout="Branded",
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

        # Receipt content settings (company-scoped) — same knobs the till/PDF receipts honor.
        Config = get_model("Configuration")
        _show_tax_id = await Config.get_config("pos_receipt_show_tax_id", self.company_id)
        _show_tax_id = True if _show_tax_id is None else bool(_show_tax_id)
        _show_logo = await Config.get_config("pos_receipt_show_logo", self.company_id)
        _show_logo = True if _show_logo is None else bool(_show_logo)
        _footer = (await Config.get_config("pos_receipt_footer", self.company_id)) or ""
        # The customer's language punctuates the figures (it is their receipt); with no
        # customer, the cashier's. The currency keeps its symbol, side and decimals.
        from fullfinity.engine.jinja_filters import (
            ambient_number_locale,
            get_contact_language_settings,
            get_number_locale,
        )
        from fullfinity.engine.template_compiler import format_monetary

        _date_format, customer_language_id = await get_contact_language_settings(env_ctx.get(), self.customer_id)
        number_format = (
            await get_number_locale(env_ctx.get(), language_id=customer_language_id)
            if customer_language_id
            else await ambient_number_locale()
        )
        m = lambda n: format_monetary(float(n or 0), cur, locale=number_format)  # noqa: E731

        head = ""
        if comp:
            if _show_logo and comp.image:
                from fullfinity.engine.utils import build_file_url

                # The logo is drawn in a 200x60 box, so the 256 rendition covers it at 2x —
                # a receipt re-renders per sale and must not carry the source artwork.
                head += (
                    f"<img src='{e(build_file_url(comp.image, size=256))}' alt='' "
                    "style='max-height:60px;max-width:200px;display:block;margin:0 auto 6px'/>"
                )
            if comp.name:
                head += f"<div style='font-size:16px;font-weight:700'>{e(comp.name)}</div>"
            for v in [comp.street, comp.city]:
                if v:
                    head += f"<div style='color:#555'>{e(v)}</div>"
            if comp.tax_number and _show_tax_id:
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
        # Server-declared fiscal/localization apparatus, anchored per region. Empty (and so
        # byte-identical to before this seam existed) on every install without a localization
        # module. The emailed copy must carry the SAME apparatus as the printed slip — a
        # receipt that disagrees with its own copy is the compliance failure.
        from ._receipt_blocks import render_blocks_html

        blocks = receipt.get("blocks")
        blk = lambda region: render_blocks_html(blocks, region)  # noqa: E731

        return (
            "<div style=\"font-family:Arial,sans-serif;max-width:360px;color:#000\">"
            f"<div style='text-align:center'>{head}</div>"
            f"{blk('header')}<hr/>"
            f"<div style='text-align:center;color:#555'>{e(receipt.get('name') or '')}</div>"
            f"{blk('pre_lines')}<hr/>"
            f"<table style='width:100%;border-collapse:collapse'>{rows}</table>"
            f"{blk('post_lines')}<hr/>"
            "<table style='width:100%;border-collapse:collapse'>"
            f"<tr><td style='color:#555'>Subtotal</td><td style='text-align:right'>{m(receipt.get('subtotal'))}</td></tr>"
            f"{tax_rows}"
            f"<tr><td style='font-weight:700'>Total</td><td style='text-align:right;font-weight:700'>{m(receipt.get('rounded_total'))}</td></tr>"
            f"{tender_rows}"
            f"<tr><td style='color:#555'>Paid</td><td style='text-align:right'>{m(receipt.get('paid'))}</td></tr>"
            + (f"<tr><td style='color:#555'>Change</td><td style='text-align:right'>{m(receipt.get('change'))}</td></tr>" if receipt.get('change') else "")
            + "</table>"
            + blk('post_totals')
            + "<hr/><div style='text-align:center;color:#555;white-space:pre-line'>"
            + (e(_footer) if _footer else "Thank you for your purchase!")
            + "</div>"
            + blk('footer')
            + "</div>"
        )

    async def _assert_return_window(cls, original):
        """Block refunding a sale past the configured return window (per its company).
        A window of 0 (or a sale with no date) means no limit."""
        window = await cls.return_window_days(original.company_id)
        if window <= 0 or original.created_date is None:
            return
        if (utc_now() - original.created_date).days > window:
            raise UserError(
                t("This sale is past the {days}-day return window and can't be refunded.", days=window)
            )

    @Model.client_callable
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
        await cls._assert_return_window(original)

        await original.fetch_related("lines")
        already = await cls._refunded_qty_by_line(original)
        line_qtys = {}
        for line in original.lines or []:
            remaining = abs(line.qty) - already.get(line.id, 0.0)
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

    @Model.client_callable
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
        await cls._assert_return_window(original)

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
            remaining = abs(ol.qty) - already.get(lid, 0.0)
            if qty > remaining + 1e-9:
                raise UserError(
                    t(
                        "Cannot refund {qty} of '{description}': only {remaining} left to refund.",
                        qty=f"{qty:g}",
                        description=ol.description,
                        remaining=f"{remaining:g}",
                    )
                )
            line_qtys[lid] = qty

        session = await get_model("RegisterSession").filter(id=session_id).first()
        if not session:
            raise MissingError("Session not found.")
        return await cls._refund_core(original, session, line_qtys)

    async def get_additional_discounts(self) -> float:
        """Seam for document-level discounts beyond the per-line ones.

        Base returns nothing; the promotions bridge subtracts the promotions that apply
        to this sale. Deliberately an AMOUNT, like the sales order's: the register used
        to express a discount as a percentage of the whole sale, which cannot say
        "only these products" or "the third one is free", and turns a fixed amount into
        a rounding artefact.
        """
        return 0.0

    async def _tax_breakdown(self):
        """Tax grouped by component label (e.g. CGST/SGST), mirroring an invoice's
        tax_breakdown so the POS receipt and display show the same split. Sums to
        tax_total (line + order discounts applied, same as the booked tax)."""
        await self.fetch_related("lines", "lines__taxes", "currency")
        # Each line's stored NET subtotal — line and order discounts already applied, and
        # an inclusive tax already backed out (PosSaleLine.calc_line). compute_breakdown
        # levies on the net; handing it the tax-inclusive amount over-states the tax.
        line_inputs = []
        for line in self.lines or []:
            taxes = await line._line_taxes()  # what the line is actually taxed with
            if taxes:
                net = line.subtotal
                # Levied on what is left after the line's share of the document discount,
                # and adding up to the line's own tax.
                line_inputs.append(
                    (taxes, net * taxable_fraction(net, line.document_discount), line.tax_amount)
                )
        rows = await get_model("Tax").compute_breakdown(line_inputs, currency=self.currency)
        return [
            {"name": row["name"], "amount": round_float(row["amount"], rounding=self._round())}
            for row in rows
        ]

    async def report_receipt(self):
        """Extra data for the printable receipt PDF (the `pos_receipt_print` report
        action's data_method). Exposes the component-grouped tax breakdown under
        `report.*` so the receipt shows real tax lines (e.g. India CGST/SGST split)
        instead of a single lump 'Tax'. Scoped to the report so it never adds compute
        cost to ordinary PosSale serialization/sync."""
        return {"tax_breakdown": await self._tax_breakdown()}

    async def _totals(self):
        await self.fetch_related("lines", "pricelist", "pricelist__currency")
        return {
            "sale_id": self.id,
            "uuid": self.uuid,
            "name": self.name,
            "subtotal": float(self.subtotal),
            "tax": float(self.tax_total),
            "tax_breakdown": await self._tax_breakdown(),
            "total": float(self.total),
            "rounded_total": float(self.rounded_total),
            # Per-line prices, so a till whose sale was repriced against an account
            # customer's pricelist can SHOW what it is about to charge. Without these the
            # cashier reads shelf prices off the cart and a different figure on the pay
            # button, and the customer is told the total is right without being told why.
            "lines": [
                {
                    "variant_id": line.product_variant_id,
                    "qty": float(line.qty),
                    "unit_price": float(line.unit_price),
                    # This line's share of the promotions, so the till taxes it on what
                    # is left — the same figure the books levy tax on.
                    "document_discount": float(line.document_discount),
                }
                for line in (self.lines or [])
            ],
            "pricelist": (
                {
                    "id": self.pricelist.id,
                    "name": self.pricelist.name,
                    "symbol": (self.pricelist.currency.symbol or "")
                    if self.pricelist.currency
                    else "",
                }
                if self.pricelist
                else None
            ),
        }

    async def _receipt_blocks(self):
        """Seam: fiscal/localization apparatus spliced into the receipt.

        Base has none. A country module overrides this, calls ``super()``, and appends its own
        blocks — the register renders them generically rather than needing to know what a
        Portuguese ATCUD line or a German TSE verification value is. Each block declares the
        region of the slip it anchors to; see ``_receipt_blocks.py`` for the vocabulary.

        **Read persisted values here — do NOT compute them.** The blocks belong to the moment
        the sale was committed:

          - Portugal's QR field ``Q`` is drawn from the signature of a hash CHAIN, and Spain's
            ``huella`` chains each record to the previous one. Recomputing on a reprint either
            yields a different value or burns a position in the chain.
          - Portugal requires a foreign-currency document's amounts converted to EUR — at the
            commit-date rate, not today's.
          - A reprint must be byte-identical to the original slip. Two differing receipts for
            one sale is itself the violation.

        So a country module stores its blocks on the sale at checkout/pay/commit time and this
        method hands the stored value back.
        """
        return []

    async def _receipt(self):
        await self.fetch_related(
            "lines", "tenders", "tenders__tender_type", "tenders__transaction", "customer"
        )
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "blocks": await self._receipt_blocks(),
            "subtotal": float(self.subtotal),
            "tax": float(self.tax_total),
            "tax_breakdown": await self._tax_breakdown(),
            "total": float(self.total),
            "rounded_total": float(self.rounded_total),
            "paid": float(self.paid),
            "tips": float(self.tip_total),
            "change": float(self.change_due),
            "customer": self.customer.name if self.customer else None,
            "lines": [
                {
                    "description": l.description,
                    "qty": float(l.qty),
                    "unit_price": float(l.unit_price),
                    "total": float(l.total),
                }
                for l in (self.lines or [])
            ],
            "tenders": [
                {
                    "name": t.tender_type.name if t.tender_type else "",
                    "kind": t.tender_type.kind if t.tender_type else None,
                    "is_cash": bool(t.tender_type.is_cash) if t.tender_type else False,
                    "amount": float(t.amount),
                    "tip": float(t.tip),
                    "brand": (t.transaction.payment_method_details or {}).get("brand") if t.transaction else None,
                    "last4": (t.transaction.payment_method_details or {}).get("last4") if t.transaction else None,
                }
                for t in (self.tenders or [])
            ],
        }

    async def action_invoice(self, invoice_date=None):
        """Issue a customer invoice for this sale (B2B, on request). The invoice books
        the revenue/tax; the session close then only settles the payment against the
        customer's receivable (so revenue isn't double-counted).

        `invoice_date` overrides the default (today) — used by an OFFLINE print-before-payment
        commit that syncs later, so the invoice books to the DELIVERY date, not the sync date
        (revenue lands in the right period). Payment terms are applied from this date."""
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
        # The register's invoice journal is an OPTIONAL OVERRIDE; fall back to the
        # company's Sale journal (the shipped company-less one always lands) rather than
        # blocking invoicing on a fresh install.
        journal = self.register.invoice_journal
        if not journal:
            journal = await get_model("Journal").resolve_default(self.company_id, "Sale")
        if not journal:
            raise UserError("Register has no invoice journal configured.")
        # The register's sales account is an OPTIONAL OVERRIDE; fall back to the company's
        # income role when unset (required=True — an invoice line must book to an account).
        sales_account = self.register.sales_account
        if not sales_account:
            sales_account = await get_model("Account").resolve_role(
                "default_income", company_id=self.company_id, required=True
            )

        # The invoice is unpaid (the customer settles it later in accounting), so it needs
        # a real term, not "due today": the customer's terms, else the company's default,
        # and the due date from them — all on the invoice itself (compute_payment_terms,
        # compute_due_date), the same answer any other way of raising it gets.
        invoice_date = invoice_date or await company_today(self.company_id)

        FinancialDocument = get_model("FinancialDocument")
        # The invoice (and its posting) is a system consequence of the cashier's
        # authorized invoice request. FinancialDocument create + post/JournalEntry are
        # invoicing_admin-only and a pos_user is not an invoicing admin, so mint and
        # post the document as a system op rather than granting POS users invoice-create.
        with elevate():
            doc = await FinancialDocument.create(
                type="Customer Invoice",
                contact=self.customer_id,
                journal=journal.id,
                company=self.company_id,
                currency=self.currency_id,
                date=invoice_date,
                # The lines carry the taxes this sale charged, already mapped through its
                # rule; the invoice must not derive another from the customer.
                tax_rule=self.tax_rule_id,
            )
            order_disc = self.order_discount_pct
            line_cmds = []
            for line in self.lines or []:
                # Fold any order-level discount into the invoice line's discount %.
                eff = 100.0 * (1 - (1 - line.discount / 100.0) * (1 - order_disc / 100.0))
                ld = {
                    "product": line.product_variant_id,
                    "description": line.description,
                    "quantity": line.qty,
                    "unit_price": line.unit_price,
                    "discount": round(eff, 4),
                    "account": sales_account.id,
                }
                if line.taxes:
                    ld["taxes"] = [["link", t.id] for t in line.taxes]
                line_cmds.append(["create", ld])
            await doc.update(lines=line_cmds)
            await doc.post()
            await self.update(invoice=doc.id)
        return doc

    async def apply_order_discount(self, pct):
        """Apply an order-level discount %. Recomputes every line so per-line totals
        (and the close GL) reflect it."""
        await self.update(order_discount_pct=pct or 0.0)
        Line = get_model("PosSaleLine")
        for line in await Line.filter(sale=self.id).all():
            await line.update(discount=line.discount)  # touch -> recompute calc_line
        return await get_model("PosSale").filter(id=self.id).first()

    async def add_tender(self, tender_type, amount, offline_captured=False, reference=None):
        return await get_model("PosTender").create(
            sale=self.id,
            tender_type=tender_type.id,
            amount=amount,
            currency=self.currency_id,
            offline_captured=offline_captured,
            reference=(reference or "").strip() or None,
        )

    async def _add_tender_from_payload(self, tender_type, payload):
        """Build a tender from a checkout/pay payload dict. Seam: the promotions
        bridge overrides this to resolve a gift-card `coupon_id` onto the tender."""
        return await self.add_tender(
            tender_type,
            payload.get("amount", 0.0),
            offline_captured=bool(payload.get("offline_captured")),
            # A cheque number / voucher serial the cashier keyed in. Carried through the
            # offline queue too — the whole point is that it is written down at the till.
            reference=payload.get("reference"),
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
            avail = lvl.quantity - lvl.reserved_quantity
            if avail <= 0:
                continue
            take = avail if avail < remaining else remaining
            picks.append((lvl.lot, take))
            remaining -= take
            if remaining <= 1e-9:
                break
        if remaining > 1e-9:
            raise UserError(
                t_plural(
                    "'{name}' is lot/serial tracked and the register has only "
                    "{on_hand} lotted unit on hand (short by "
                    "{short_by}). Any unlotted stock can't be sold until lots "
                    "are assigned to it in inventory.",
                    "'{name}' is lot/serial tracked and the register has only "
                    "{on_hand} lotted units on hand (short by "
                    "{short_by}). Any unlotted stock can't be sold until lots "
                    "are assigned to it in inventory.",
                    count=round(qty - remaining, 3),
                    name=product.name,
                    on_hand=round(qty - remaining, 3),
                    short_by=round(remaining, 3),
                )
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
        # An on-account sale is settled by its invoice (open AR the customer pays later), not
        # by tenders — so it carries no payment and the underpaid check doesn't apply.
        settled_by_invoice = bool(self.invoice_id)
        # Only positive (money-in) sales can be underpaid; a refund pays money out.
        if not settled_by_invoice and (self.rounded_total) >= 0 and round_float(
            (self.paid) - (self.rounded_total), rounding=rounding
        ) < 0:
            raise UserError(t("Sale {name} is underpaid: paid {paid}, due {due}.", name=self.name, paid=self.paid, due=self.rounded_total))

        TransferMove = get_model("TransferMove")
        stock_loc = await self.register.resolved_stock_location()
        await self.register.fetch_related("customer_location")
        cust_loc = self.register.customer_location
        for line in self.lines:
            if not line.product_variant:
                continue
            await line.product_variant.fetch_related("product")
            sold_product = line.product_variant.product
            if sold_product and sold_product.track_inventory is False and not sold_product.is_kit:
                continue
            qty = line.qty
            if qty == 0:
                continue

            # A kit carries no stock of its own — what leaves the shop is its components.
            # Selling one moves each component instead of the bundle; the ticket still
            # shows (and charges for) the kit. Returns run the same list backwards.
            if sold_product and sold_product.is_kit:
                # No lot is carried down: a lot the cashier picked names a unit of the
                # bundle, which holds no stock — each component draws its own FIFO.
                for component, comp_qty in await self._kit_components(line, qty):
                    await self._record_stock_move(
                        component, comp_qty, None, stock_loc, cust_loc, TransferMove
                    )
                continue

            await line.fetch_related("lot")
            await self._record_stock_move(
                line.product_variant, qty, line.lot, stock_loc, cust_loc, TransferMove
            )

        # Coupons, gift cards, and loyalty settle here when the promotions bridge
        # is installed (gift-card redemption, gift-card sale, loyalty earn/redeem).
        # Once per SALE, after every line has moved its stock — it had drifted into
        # `_record_stock_move`, which runs per line and not at all for a sale that moves
        # no stock. A gift-card-only ticket therefore never settled and never reached
        # Done: no card was issued, no loyalty posted, and the sale sat in Draft.
        await self._on_pos_finalized()

        await self.update(state="Done")
        return self

    async def _kit_components(self, line, qty):
        """The stock-moving components behind one kit line, as `(variant, quantity)`.

        Flattened, so a kit inside a kit yields the leaves rather than a bundle that
        would move nothing (`get_flattened_components` also guards the circular case).
        Component quantities are per one unit of the kit, so they scale by the line's
        own quantity — sign included, which is what makes a refund walk the list back
        into stock.
        """
        Bom = get_model("Bom")
        ProductVariant = get_model("ProductVariant")

        bom = await Bom.find_bom(
            product=line.product_variant.product_id,
            product_variant=line.product_variant,
        )
        if not bom:
            # `is_kit` is computed from exactly this BoM existing, so there is no ordinary
            # path here — only a bill archived between ringing the sale and finalising it.
            # Moving the bundle instead would write a stock level for a product that has
            # none, so the honest outcome is no move and a loud server-side record.
            logger.warning(
                "POS %s: '%s' is a kit with no active Kit BoM — no stock moved for that line.",
                self.name,
                line.product_variant.product.name,
            )
            return []

        flattened = await bom.get_flattened_components(line.product_variant)
        if not flattened:
            return []

        variants = await ProductVariant.filter(id__in=list(flattened.keys())).prefetch_related("product").all()
        components = []
        for variant in variants:
            # A service or other untracked component inside a kit moves nothing, exactly
            # as it would if it were rung up on its own line.
            if not variant.product or not variant.product.track_inventory:
                continue
            components.append((variant, flattened[variant.id] * qty))
        return components

    async def _record_stock_move(self, variant, qty, lot, stock_loc, cust_loc, TransferMove):
        """One line's (or one kit component's) stock movement.

        Per-line sign handles returns/exchanges on one ticket: qty > 0 sells (stock ->
        customer), qty < 0 returns (customer -> stock).
        """
        if qty > 0:
            # A lot the cashier picked at the register wins; otherwise draw FIFO.
            pairs = [(lot, qty)] if lot else await self._resolve_lots(variant, stock_loc, qty)
            for picked_lot, take in pairs:
                await TransferMove.record(
                    product_variant=variant,
                    quantity=take,
                    source_location=stock_loc,
                    dest_location=cust_loc,
                    move_type="Delivery",
                    lot=picked_lot,
                    origin=self.name,
                    # A register sells goods that are physically in hand, so the
                    # books may trail reality — allow the sale to drive stock negative.
                    allow_negative=True,
                )
        else:
            # Return: goods come back into stock. Receipt with no source mirrors the
            # sale's Delivery (which had no real destination — the customer is a sink).
            # allow_negative for the same reason the Delivery uses it: a register's books
            # may trail reality (POS sales can drive on-hand negative), and a return must
            # never be blocked just because on-hand is still negative after adding stock.
            await TransferMove.record(
                product_variant=variant,
                quantity=-qty,
                dest_location=stock_loc,
                move_type="Receipt",
                origin=self.name,
                allow_negative=True,
            )

    async def _on_pos_finalized(self):
        """Seam run after stock moves, before the sale is marked Done. Base does
        nothing; the pos_promotions bridge redeems/sells gift cards and posts
        loyalty points."""
        return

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
            # The price the customer PAID comes back, not the shelf price: the sale's
            # order discount and each line's share of its promotions ride on the refund.
            # Without them a sale rung at 10% off refunded at full price.
            order_discount_pct=original.order_discount_pct,
            is_refund=True,
            refunded_sale=original.id,
        )
        Line = get_model("PosSaleLine")
        for line in original.lines or []:
            full_qty = abs(line.qty)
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
                taxes=[["link", t.id] for t in (line.taxes or [])],
                refunded_line=line.id,
                document_discount=-line.document_discount * (qty / full_qty) if full_qty else 0.0,
            )
        return refund


class PosSaleLine(Model):
    _verbose_name = "Sale Line"
    _name_field = "description"

    sale = ManyToOne("PosSale", related_name="lines", required=True, on_delete="CASCADE", description="Sale")
    product_variant = ManyToOne(
        "ProductVariant", related_name="pos_sale_lines", on_delete="RESTRICT", description="Product"
    )
    description = Char(max_length=255, required=True, description="Description")
    qty = Float(default=1.0, description="Quantity", precision="uom__rounding", suffix_field="uom")
    unit_price = Monetary(default=0.0, currency_field="currency", description="Unit Price")
    discount = Float(default=0.0, description="Discount %")
    uom = ManyToOne("UoM", related_name="pos_sale_lines", on_delete="SET NULL", description="UoM")
    # Defaults to the company's own base currency — the amounts on this record are
    # held in it, and a blank leaves every Monetary here with no currency to render
    # or convert against. A caller that means another currency simply passes one.
    currency = ManyToOne(
        "Currency",
        related_name="pos_sale_lines",
        on_delete="SET NULL",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )
    taxes = ManyToMany("Tax", through="FkPosSaleLineTax", related_name="pos_sale_lines", description="Taxes")
    note = Char(max_length=255, description="Note")
    # === Configurator selections (options that don't define the variant) ===
    # A Never-mode value and its typed text define no variant, so there is no row for them
    # to live on — they ride here, exactly as they do on a sale order line, and they are
    # what lets the register sell a configurable product OFFLINE: nothing has to be
    # materialised server-side to record the choice.
    no_variant_values = ManyToMany(
        "ProductAttributeValue",
        through="FkPosSaleLineNoVariantValue",
        related_name="pos_sale_lines_no_variant",
        description="Options",
    )
    custom_values = JSON(default={}, description="Custom Values")
    # Sum of the Never-mode surcharges. Variant-defining ones are already inside the
    # variant's list price — see SaleOrderLine.option_price_extra for the double-count this
    # separation exists to prevent.
    option_price_extra = Monetary(default=0.0, currency_field="currency", description="Options Surcharge")
    refunded_line = ManyToOne("PosSaleLine", related_name="refund_lines", on_delete="SET NULL", description="Refund Of")
    lot = ManyToOne("Lot", related_name="pos_sale_lines", on_delete="SET NULL", description="Lot/Serial")

    # This line's share of the sale's document-level discounts (promotions, coupons) —
    # what the till granted, spread over the goods it applies to. A discount lowers the
    # price, so the line's tax is levied on what is left of it: tax is charged on what
    # the customer pays. Negative on a refund line, which gives the share back.
    document_discount = Monetary(
        default=0.0,
        currency_field="currency",
        description="Document Discount",
        hint="This line's share of the sale's promotions; the line is taxed on what remains.",
    )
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

    @Model.calculate("qty", "unit_price", "discount", "taxes", "sale__order_discount_pct", "document_discount")
    async def calc_line(self):
        for record in self:
            await record._calc_line_core()

    async def _line_taxes(self):
        """Taxes applied to this line. Seam: the promotions bridge returns none for
        a gift-card-sale line (tax defers to redemption)."""
        return list(self.taxes or [])

    def _sells_gift_card(self):
        """Whether this line sells a gift card (its revenue is a liability, not
        income). Base never does; the promotions bridge overrides this."""
        return False

    async def _calc_line_core(self):
        """Net / tax / gross for the line, honoring price-included vs price-added taxes.
        The sale's order-level discount is applied here (on top of the line discount) so
        every per-line total — and thus the close GL aggregation — reflects it."""
        await self.fetch_related("taxes", "currency", "sale")
        Tax = get_model("Tax")
        taxes = await self._line_taxes()
        discount = self._combined_discount()
        # The figures every other document line gives for the same inputs (Tax.compute_line)
        # — the till's `lineAmounts` follows the same rule, pinned by taxMath.fixture.json.
        amounts = await Tax.compute_line(taxes, self.qty, self.unit_price, discount, currency=self.currency)
        if taxes and self.document_discount:
            # Tax on what is paid: the line's share of the document discount comes off the
            # base (tax is linear in the base for a fixed rate, so scaling stays exact for
            # any mix of inclusive, exclusive and compounding taxes).
            amounts = await Tax.compute_line(
                taxes, self.qty, self.unit_price, discount, currency=self.currency,
                fraction=taxable_fraction(amounts["subtotal"], self.document_discount),
            )
        self.subtotal = amounts["subtotal"]
        self.tax_amount = amounts["tax"]
        self.total = amounts["total"]

    def _combined_discount(self) -> float:
        """The line discount and the sale's order-level discount as one percentage — both
        come off the price, one after the other."""
        order_disc = (self.sale.order_discount_pct) if self.sale else 0
        return 100.0 * (1 - (1 - (self.discount) / 100.0) * (1 - order_disc / 100.0))

    async def tax_distribution(self):
        """{account_id: tax_amount} for this line."""
        dist = {}
        for posting in await self.tax_postings():
            dist[posting["account"]] = dist.get(posting["account"], 0.0) + posting["amount"]
        return dist

    async def tax_postings(self):
        """This line's tax as the shift close books it: one item per tax and account —
        ``{account, tax_id, tax_side, amount, base}``. The tax and the base it taxed travel
        with the amount, because the tax return reads both off the journal item: booked
        with the account alone, every sale rung up at the till was missing from the return.
        """
        await self.fetch_related("taxes", "sale", "currency")
        # The same taxes the line's totals were computed with (a gift-card sale has none).
        taxes = await self._line_taxes()
        if not taxes:
            return []
        # The line's own tax — already levied on what is left after its share of the
        # document discount (calc_line) — split over its accounts to the cent, so the
        # shift close books exactly what the receipt charged.
        split = await get_model("Tax").split_tax(
            taxes, self.subtotal, self.tax_amount, currency=self.currency
        )
        return [
            {
                "account": tl["account"],
                "tax_id": tl.get("tax_id"),
                "tax_side": tl.get("tax_side"),
                "amount": tl.get("amount") or 0.0,
                "base": tl.get("base") or 0.0,
            }
            for tl in split
            if tl.get("account") is not None
        ]


class PosTender(Model):
    """A payment applied to a sale, posting to its tender type's journal.

    Electronic tenders (Card/QR) carry the `transaction` that settled them — the
    `PaymentTransaction` keeps the gateway ref + brand/last4 and is what later
    reconciles against the provider's payout. `tip` is charged on top of `amount`
    (card), so `amount` is what counts toward the sale's due."""

    _verbose_name = "Tender"
    _name_field = "tender_type"

    sale = ManyToOne("PosSale", related_name="tenders", required=True, on_delete="CASCADE", description="Sale")
    tender_type = ManyToOne(
        "PosTenderType", related_name="tenders", required=True, on_delete="RESTRICT", description="Tender Type"
    )
    amount = Monetary(default=0.0, currency_field="currency", description="Amount")
    tip = Monetary(default=0.0, currency_field="currency", description="Tip")
    # Defaults to the company's own base currency — the amounts on this record are
    # held in it, and a blank leaves every Monetary here with no currency to render
    # or convert against. A caller that means another currency simply passes one.
    currency = ManyToOne(
        "Currency",
        related_name="pos_tenders",
        on_delete="SET NULL",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )
    transaction = ManyToOne(
        "PaymentTransaction",
        related_name="pos_tenders",
        on_delete="SET NULL",
        clone=False,
        description="Payment Transaction",
        hint="The electronic settlement (card terminal / QR) backing this tender.",
    )
    reference = Char(
        max_length=80,
        description="Reference",
        hint="Identifier the cashier recorded with this payment — a cheque number, a voucher "
        "serial. Captured by tenders whose flow is `reference`; blank for the rest.",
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


def taxable_fraction(net: float, document_discount) -> float:
    """The fraction of a POS line's net still taxed after its share of the document
    discount. Signs follow the line: a refund line's net and share are both negative.
    The till's `taxableFraction` (PosRegister/taxMath.js) is the same function, pinned
    by taxMath.fixture.json."""
    if not net:
        return 1.0
    remaining = net - (document_discount or 0.0)
    if (remaining > 0) != (net > 0):
        return 0.0
    return remaining / net

