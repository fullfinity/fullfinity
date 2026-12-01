# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class RegisterSession(Model):
    """An open period of a register — from opening float to cash-up. Sales attach to
    the open session; closing it counts each tender, computes cash over/short, and
    posts one balanced summary entry to the general ledger.
    """

    _verbose_name = "Register Session"
    _name_field = "name"
    _track = True

    # Freeze a closed session — closing counts each tender, computes cash over/short,
    # and posts one balanced GL summary entry, so the counted/expected/difference figures
    # and the closing entry are reconciled and must not change afterward. Only `state`
    # stays writable (there is no reopen today, but the freeze must never lock the state
    # field itself). The close transition writes counted/expected/difference/closed_at/
    # entry while the record is still Open (pre-update state, not yet frozen), so those
    # need no exclusion. Enforced backend + UI.
    _controlled_edits = [{
        "rows": True,
        "exclusions": ["state"],
        "condition": "Q(state__in=['Closed'])",
    }]

    name = Char(max_length=50, default="New", description="Reference", clone=False)
    register = ManyToOne(
        "PosRegister", related_name="sessions", required=True, on_delete="RESTRICT", description="Register"
    )
    cashier = ManyToOne(
        "User",
        related_name="pos_sessions",
        on_delete="SET NULL",
        description="Cashier",
        filter="Q(groups__identifier='core_internal')",
    )
    company = ManyToOne(
        "Company",
        related_name="pos_sessions",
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
        related_name="pos_sessions",
        on_delete="SET NULL",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )

    state = Selection(
        # Closing is one action (count, post, close), so there is no "being closed" state.
        choices=["Opening", "Open", "Closed"],
        default="Opening",
        max_length=10,
        clone=False,
        description="Status",
    )
    opening_float = Monetary(default=0.0, currency_field="currency", description="Opening Float")
    closing_cash_counted = Monetary(default=0.0, currency_field="currency", description="Counted Cash")
    expected_cash = Monetary(default=0.0, currency_field="currency", description="Expected Cash")
    cash_difference = Monetary(default=0.0, currency_field="currency", description="Cash Over / Short")

    opened_at = Datetime(description="Opened At")
    closed_at = Datetime(description="Closed At")
    entry = ManyToOne(
        "JournalEntry", related_name="pos_sessions", on_delete="SET NULL", clone=False, description="Closing Entry"
    )

    # Both written by the register. A sale keyed in from the back office would skip pricing,
    # tax and tender posting; a cash move added inline would skip the open-session and
    # amount guards on `action_cash_move`.
    sales = OneToMany("PosSale", related_name="session", description="Sales", readonly=True)
    cash_moves = OneToMany("PosCashMove", related_name="session", description="Cash Moves", readonly=True)

    async def create(cls, records):
        Company = get_model("Company")
        Register = get_model("PosRegister")
        for rec in records:
            # A session books to its register's company (multi-company: not the
            # operating user's), with the currency of that company.
            if not rec.get("company") and rec.get("register"):
                rid = rec["register"] if isinstance(rec["register"], (int, str)) else rec["register"].id
                reg = await Register.filter(id=rid).first()
                if reg:
                    rec["company"] = reg.company_id
            if not rec.get("currency") and rec.get("company"):
                cid = rec["company"] if isinstance(rec["company"], (int, str)) else rec["company"].id
                comp = await Company.filter(id=cid).first()
                if comp:
                    await comp.fetch_related("currency")
                    if comp.currency:
                        rec["currency"] = comp.currency.id
        result = await super().create(records)
        for s in result:
            if not s.name or s.name == "New":
                n = await get_model("RegisterSession").filter(register=s.register_id).count()
                await s.fetch_related("register")
                code = s.register.code if s.register else "POS"
                await s.update(name=f"{code}-{n:04d}")
        return result

    async def action_open(self, opening_float=0.0, cashier=None):
        """Open the session with a counted opening float."""
        if self.state != "Opening":
            raise UserError("Only a session in 'Opening' can be opened.")
        vals = {"state": "Open", "opening_float": opening_float, "opened_at": utc_now()}
        if cashier is not None:
            vals["cashier"] = cashier if isinstance(cashier, (int, str)) else cashier.id
        await self.update(**vals)
        return self

    @Model.client_callable
    async def open_for(cls, register_id, opening_float=0.0, cashier_id=None):
        """UI helper: return the register's open session, or open a new one."""
        register = await get_model("PosRegister").filter(id=register_id).first()
        if not register:
            raise MissingError(t("Register {register_id} not found.", register_id=register_id))
        existing = await cls.filter(register=register_id, state="Open").first()
        if existing:
            return {"id": existing.id, "name": existing.name, "state": existing.state}
        session = await cls.create(register=register_id)
        await session.action_open(opening_float=opening_float, cashier=cashier_id)
        return {"id": session.id, "name": session.name, "state": session.state}

    @Model.client_callable
    async def close_ui(cls, session_id, counted_cash=0.0):
        """UI helper: close a session and return its Z report."""
        session = await cls.filter(id=session_id).first()
        if not session:
            raise MissingError(t("Session {session_id} not found.", session_id=session_id))
        await session.action_close(counted_cash=counted_cash)
        return await session.report()

    @Model.client_callable
    async def x_report(cls, session_id):
        """Mid-shift X report for an open session (read-only — does not close the till)."""
        session = await cls.filter(id=session_id).first()
        if not session:
            raise MissingError(t("Session {session_id} not found.", session_id=session_id))
        return await session.report()

    @Model.client_callable
    async def cash_move(cls, session_id, kind, amount, reason=None):
        """UI helper: record a drawer paid-in / paid-out on an open session."""
        if kind not in ("In", "Out"):
            raise UserError("Cash move kind must be 'In' or 'Out'.")
        if not amount or float(amount) <= 0:
            raise UserError("Enter a cash amount greater than zero.")
        session = await cls.filter(id=session_id).first()
        if not session:
            raise MissingError(t("Session {session_id} not found.", session_id=session_id))
        await session.add_cash_move(kind, float(amount), reason=(reason or "").strip() or None)
        return {"ok": True}

    async def add_cash_move(self, kind, amount, reason=None):
        """Record a cash drawer paid-in / paid-out ('In' / 'Out') during the session."""
        if self.state != "Open":
            raise UserError("Cash moves require an open session.")
        return await get_model("PosCashMove").create(
            session=self.id,
            kind=kind,
            amount=amount,
            reason=reason,
            currency=self.currency_id,
        )

    async def action_close(self, counted_cash=0.0):
        """Count tenders, compute over/short, and post one balanced summary entry.

        Whoever may update the session may close it — a cashier closes their own shift. Every
        read the close then makes is the books': the register's journals and accounts, each
        tender's journal, the invoices it settles. A cashier reads none of them and is not
        meant to, so those reads run as the register, like the posting they feed. Before this,
        the posting alone was elevated and the reads ahead of it refused a cashier the close.
        """
        if self.state != "Open":
            raise UserError("Only an open session can be closed.")
        await type(self).validate_access([self], "update", env_ctx.get())
        with elevate():
            return await self._close_books(counted_cash)

    async def _close_books(self, counted_cash):
        await self.fetch_related(
            "register",
            "register__sale_journal",
            "register__sales_account",
            "register__cash_difference_account",
            "register__invoice_journal",
            "register__invoice_journal__default_account",
            "register__gift_card_account",
            "register__tip_account",
            "currency",
            "sales",
            "cash_moves",
        )
        register = self.register
        rounding = self.currency.rounding if self.currency else 0.01

        if not register.sale_journal:
            raise UserError("Register has no sales journal configured.")

        # Register account fields are OPTIONAL OVERRIDES: use the register's account when
        # set, otherwise fall back to the company's named account role. POS posting must
        # book to a real account, so unresolved roles raise (required=True).
        Account = get_model("Account")
        company_id = self.company_id
        sales_account = register.sales_account
        if not sales_account:
            sales_account = await Account.resolve_role("default_income", company_id=company_id, required=True)
        cash_difference_account = register.cash_difference_account
        if not cash_difference_account:
            cash_difference_account = await Account.resolve_role("cash_difference", company_id=company_id, required=True)

        # --- aggregate the session's completed sales ---
        tender_totals = {}  # (account_id, contact_id) -> {"account", "contact", "amount", "is_cash"}
        cash_account_id = None
        net_total = 0.0
        gift_card_net = 0.0  # gift cards sold -> liability, not income
        tip_total = 0.0  # tips collected -> liability (owed to staff), not income
        rounding_total = 0.0
        tax_by_account = {}
        ar_settlements = []  # print-before-payment sales paid at the till: cash settles the AR

        for sale in self.sales or []:
            if sale.state != "Done":
                continue
            await sale.fetch_related(
                "lines",
                "tenders",
                "tenders__tender_type",
                "tenders__tender_type__journal",
                "tenders__tender_type__journal__default_account",
                "invoice",
            )
            # An on-account sale is settled by its own posted invoice (which books revenue +
            # the customer's open AR). So the close only recognizes revenue for NON-invoiced
            # sales, and never touches receivables — the invoice owns them.
            invoiced = bool(sale.invoice_id)

            if not invoiced:
                # Revenue recognized here. (For invoiced sales the invoice books it.)
                rounding_total += sale.rounding_diff
                for line in sale.lines or []:
                    if line._sells_gift_card():
                        gift_card_net += line.subtotal  # -> liability, not income
                        continue
                    net_total += line.subtotal
                    for posting in await line.tax_postings():
                        key = (posting["account"], posting["tax_id"], posting["tax_side"])
                        bucket = tax_by_account.setdefault(key, {"amount": 0.0, "base": 0.0})
                        bucket["amount"] += posting["amount"]
                        bucket["base"] += posting["base"]

            sale_cash_key = None  # the cash leg any change is handed back from
            for tender in sale.tenders or []:
                tt = tender.tender_type
                # A money tender debits its journal's account; a gift card, points or an
                # account tender debits what it really is (PosTenderType._close_account).
                account, names_customer = await tt._close_account(register) if tt else (None, False)
                if not account:
                    tender_name = tt.name if tt else "?"
                    raise UserError(t("Tender '{name}' has no journal/account.", name=tender_name))
                contact_id = sale.customer_id if names_customer else None
                if names_customer and not contact_id:
                    raise UserError(t(
                        "Sale {sale} was paid with {tender}, which bills a customer's account, "
                        "but it has no customer.", sale=sale.name, tender=tt.name))
                # A tip is extra money received on top of the goods amount: it raises the
                # debit to the tender (the actual sum collected) and is credited to the tip
                # liability below — never to income or the invoice/receivable.
                tip = tender.tip
                tip_total += tip
                key = (account.id, contact_id)
                slot = tender_totals.setdefault(
                    key, {"account": account.id, "contact": contact_id, "amount": 0.0, "is_cash": tt.is_cash}
                )
                slot["amount"] += tender.amount + tip
                if tt.is_cash:
                    cash_account_id = account.id
                    sale_cash_key = key

            # Change is handed back out of the cash drawer, so the cash *kept* is the tender
            # less the change. Netting it here keeps the entry balanced and the drawer's
            # expected cash right — without it, an over-tendered cash sale books the whole
            # tender and the entry is off by exactly the change.
            change = sale.change_due
            if change and sale_cash_key is not None:
                tender_totals[sale_cash_key]["amount"] -= change

            # Print-before-payment (invoiced) sale that was PAID at the till: the invoice already
            # booked revenue + the customer's open AR, so the cash collected settles the
            # RECEIVABLE, not income. Record a per-invoice AR credit (reconciled to the invoice
            # after posting, so it flips to Paid). On-account sales have no tender and skip this
            # — their invoice stays open. This is the one case where the close touches AR.
            if invoiced and (sale.tenders or []):
                goods_cash = round_float(sale.paid - sale.change_due, rounding=rounding)
                if round_float(goods_cash, rounding=rounding) != 0:
                    await sale.fetch_related(
                        "invoice__entry", "invoice__entry__lines", "invoice__entry__lines__account"
                    )
                    inv = sale.invoice
                    ar_line = next(
                        (l for l in (inv.entry.lines if inv and inv.entry else [])
                         if l.account and l.account.type in ("Receivable", "Payable")),
                        None,
                    )
                    if ar_line:
                        residual = abs(ar_line.amount_residual)
                        fully_paid = round_float(sale.paid - sale.rounded_total, rounding=rounding) >= 0
                        if fully_paid:
                            credit_amt = residual                      # clear the invoice in full
                            rounding_total += sale.rounding_diff  # book the total-vs-rounded gap
                        else:
                            credit_amt = min(goods_cash, residual)     # partial cash settles part of the AR
                        if round_float(credit_amt, rounding=rounding) > 0:
                            ar_settlements.append({
                                "account": ar_line.account_id,
                                "contact": ar_line.contact_id,
                                "inv_ar_line": ar_line.id,
                                "inv_residual": residual,
                                "credit": credit_amt,
                                "invoice": inv,
                            })

        cash_collected = sum(s["amount"] for s in tender_totals.values() if s["is_cash"])
        cash_in = sum(m.amount for m in (self.cash_moves or []) if m.kind == "In")
        cash_out = sum(m.amount for m in (self.cash_moves or []) if m.kind == "Out")
        expected_cash = round_float((self.opening_float) + cash_collected + cash_in - cash_out, rounding=rounding)
        cash_diff = round_float((counted_cash or 0) - expected_cash, rounding=rounding)

        # --- build the balanced summary entry ---
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        # The session-close summary posts to the GL (JournalEntry/Line, invoicing_admin/
        # bookkeeper only). A cashier (pos_user) closing their register isn't an
        # accounting user, so create + post the entry as a system op.
        with elevate():
            entry = await JournalEntry.create(
                date=await company_today(self.company_id),
                journal=register.sale_journal.id,
                state="Draft",
                reference=f"POS {self.name}",
                currency=self.currency.id if self.currency else None,
            )
        label = f"POS {self.name}"
        lines = []

        def _line(account_id, debit, credit, contact_id=None, **extra):
            lines.append(
                {
                    "entry": entry.id,
                    "account": account_id,
                    "contact": contact_id,
                    "label": label,
                    "debit": debit,
                    "credit": credit,
                    "amount_currency": None,
                    **extra,
                }
            )

        def dr(account_id, amount, contact_id=None):
            # Sign-aware: a negative debit (e.g. a refund leg) becomes a credit, so the
            # same aggregation handles sales and refunds in one session.
            amount = round_float(amount, rounding=rounding)
            if amount >= 0:
                _line(account_id, amount, 0.0, contact_id)
            else:
                _line(account_id, 0.0, -amount, contact_id)

        def cr(account_id, amount, **extra):
            amount = round_float(amount, rounding=rounding)
            _line(account_id, 0.0, amount, **extra) if amount >= 0 else _line(account_id, -amount, 0.0, **extra)

        for slot in tender_totals.values():
            if round_float(slot["amount"], rounding=rounding) != 0:
                dr(slot["account"], slot["amount"], slot["contact"])
        if round_float(net_total, rounding=rounding) != 0:
            cr(sales_account.id, net_total)
        if round_float(gift_card_net, rounding=rounding) != 0:
            cr((await register._gift_card_account()).id, gift_card_net)
        if round_float(tip_total, rounding=rounding) != 0:
            tip_account = register.tip_account
            if not tip_account:
                tip_account = await Account.resolve_role("tip_liability", company_id=company_id, required=True)
            cr(tip_account.id, tip_total)
        # Each tax line names its tax and the base it taxed — the tax return is read off
        # exactly these two fields, so a till's tax booked without them was never declared.
        for (acct_id, tax_id, tax_side), bucket in tax_by_account.items():
            if round_float(bucket["amount"], rounding=rounding) != 0:
                cr(acct_id, bucket["amount"], tax=tax_id, tax_side=tax_side,
                   tax_base=round_float(bucket["base"], rounding=rounding))
        # cash rounding: rounded_total - exact total collected = small gain/loss
        rdiff = round_float(rounding_total, rounding=rounding)
        if rdiff != 0:
            (cr if rdiff > 0 else dr)(cash_difference_account.id, abs(rdiff))
        # cash over/short: physical count vs expected
        if cash_diff != 0 and cash_account_id:
            if cash_diff > 0:  # overage
                dr(cash_account_id, cash_diff)
                cr(cash_difference_account.id, cash_diff)
            else:  # shortage
                cr(cash_account_id, -cash_diff)
                dr(cash_difference_account.id, -cash_diff)

        # Per-invoice AR settlement lines (print-before-payment sales paid at the till). One line
        # per invoice, carrying the invoice's contact so the AR subledger/statement stays correct;
        # reconciled to the invoice's receivable line after posting so it shows Paid.
        ar_line_dicts = [
            {
                "entry": entry.id,
                "account": s["account"],
                "contact": s["contact"],
                "label": label,
                "debit": 0.0,
                "credit": round_float(s["credit"], rounding=rounding),
                "amount_currency": None,
            }
            for s in ar_settlements  # collection already guarantees credit > 0 (kept 1:1 for the zip below)
        ]

        if lines or ar_line_dicts:
            with elevate():
                if lines:
                    await JournalEntryLine.create(lines)
                ar_records = await JournalEntryLine.create(ar_line_dicts) if ar_line_dicts else []
                await entry.post()
                # Reconcile each AR credit against its invoice's receivable line -> flips it Paid.
                Reconciliation = get_model("Reconciliation")
                for rec_line, s in zip(ar_records, ar_settlements):
                    amt = round_float(min(s["inv_residual"], s["credit"]), rounding=rounding)
                    if amt <= 0:
                        continue
                    await Reconciliation.create(
                        debit_line=s["inv_ar_line"],   # customer invoice AR line (debit balance)
                        credit_line=rec_line.id,       # this close's AR credit
                        amount=amt,
                        currency=self.currency.id if self.currency else None,
                        exchange_rate=1.0,
                        date=await company_today(self.company_id),
                    )
                    # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
                    # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
                    # persists both on its own. Recomputing by hand here dates from a time when that
                    # chain stopped one model short; it does not any more.

        await self.update(
            state="Closed",
            closing_cash_counted=counted_cash,
            expected_cash=expected_cash,
            cash_difference=cash_diff,
            closed_at=utc_now(),
            entry=entry.id if lines else None,
        )
        return self

    async def _report_blocks(self):
        """Seam: fiscal/localization apparatus spliced into the X/Z session report.

        Base has none. A country module overrides this, calls ``super()``, and appends blocks
        anchored to ``SESSION_REGIONS`` — the session report is a different document from a
        receipt (counts and breakdowns, no lines), so it has its own landmarks.

        This matters because the Z report is the DAILY CLOSURE artifact: several fiscal
        regimes prescribe its content, give it its own sequence, and require it retained. A
        module could put a signed QR on every receipt and still have nothing to put on the
        one document an inspector asks for.

        Like the receipt's blocks, a country module should PERSIST what it computes at close
        rather than recomputing here — a Z report reprinted later must be the same document,
        and its counter must not advance for a reprint.
        """
        return []

    async def report(self):
        """X/Z report data — sale/refund counts, net/tax/gross, tender and tax
        breakdowns, and cash reconciliation. Read-only: safe mid-session (X) or at
        close (Z)."""
        blocks = await self._report_blocks()
        await self.fetch_related("currency", "sales", "cash_moves", "cashier")
        rounding = self.currency.rounding if self.currency else 0.01
        sale_count = refund_count = 0
        net = tax = gross = 0.0
        tenders = {}
        taxes = {}
        cash_collected = 0.0

        for sale in self.sales or []:
            if sale.state != "Done":
                continue
            if (sale.total) < 0 or sale.is_refund:
                refund_count += 1
            else:
                sale_count += 1
            net += sale.subtotal
            tax += sale.tax_total
            gross += sale.total
            await sale.fetch_related("tenders", "tenders__tender_type", "lines", "lines__taxes")
            cash_name = None
            for t in sale.tenders or []:
                tname = t.tender_type.name if t.tender_type else "?"
                tenders[tname] = tenders.get(tname, 0.0) + t.amount
                if t.tender_type and t.tender_type.is_cash:
                    cash_collected += t.amount
                    cash_name = tname
            # Change goes back out of the drawer — the same netting the close applies. Without
            # it the X report, and the expected figure the register's close dialog shows,
            # counted the cash HANDED OVER rather than the cash KEPT: a 50 note for a 43 sale
            # expected 7 more in the drawer than the close itself then booked, so a cashier
            # who counted correctly was shown short by every sale's change.
            if cash_name is not None and sale.change_due:
                cash_collected -= sale.change_due
                tenders[cash_name] -= sale.change_due
            # Aggregate the same component-split breakdown the receipt shows
            # (CGST/SGST rendered separately), reusing the sale's own helper so
            # the session's "Taxes Collected" reconciles line-for-line with the
            # receipts and posts under the correct legal component names.
            for tb in await sale._tax_breakdown():
                taxes[tb["name"]] = taxes.get(tb["name"], 0.0) + (tb["amount"] or 0)

        cash_in = sum(m.amount for m in (self.cash_moves or []) if m.kind == "In")
        cash_out = sum(m.amount for m in (self.cash_moves or []) if m.kind == "Out")
        expected_cash = round_float((self.opening_float) + cash_collected + cash_in - cash_out, rounding=rounding)

        def rnd(d):
            return {k: round_float(v, rounding=rounding) for k, v in d.items()}

        return {
            "session": self.name,
            "state": self.state,
            "cashier": self.cashier.name if self.cashier else None,
            # Fiscal/localization apparatus, anchored per region. Empty for every install
            # without a localization module, so the report renders exactly as it did.
            "blocks": blocks,
            "sale_count": sale_count,
            "refund_count": refund_count,
            "net": round_float(net, rounding=rounding),
            "tax": round_float(tax, rounding=rounding),
            "gross": round_float(gross, rounding=rounding),
            "tenders": rnd(tenders),
            "taxes": rnd(taxes),
            "opening_float": self.opening_float,
            "cash_in": round_float(cash_in, rounding=rounding),
            "cash_out": round_float(cash_out, rounding=rounding),
            "expected_cash": expected_cash,
            "counted_cash": self.closing_cash_counted,
            "cash_difference": self.cash_difference,
        }

    async def report_pdf(self):
        """Extra data for the printable X/Z report PDF (the `report_pdf` report action's
        data_method). Wraps `report()` — the same tested X/Z aggregation the register uses
        — and reshapes the tender/tax breakdowns as ordered lists (with a per-method sale
        count on tenders), plus the derived cash-sales figure for the reconciliation panel.
        Read-only: safe mid-session (X) or at close (Z)."""
        data = await self.report()
        rounding = self.currency.rounding if self.currency else 0.01

        # Per-tender-method sale count, to sit beside each method's amount.
        await self.fetch_related("sales")
        tender_counts = {}
        for sale in self.sales or []:
            if sale.state != "Done":
                continue
            await sale.fetch_related("tenders", "tenders__tender_type")
            for tender in sale.tenders or []:
                tname = tender.tender_type.name if tender.tender_type else "?"
                tender_counts[tname] = tender_counts.get(tname, 0) + 1

        data["tender_lines"] = [
            {"name": name, "amount": amount, "count": tender_counts.get(name, 0)}
            for name, amount in data["tenders"].items()
        ]
        data["tax_lines"] = [{"name": name, "amount": amount} for name, amount in data["taxes"].items()]
        # Pre-rendered per region, using the same renderer as the emailed receipt — the Jinja
        # template then prints strings instead of learning the block vocabulary, which would
        # have made it a SIXTH implementation of one contract.
        from ._receipt_blocks import SESSION_REGIONS, render_blocks_html

        data["block_html"] = {
            region: render_blocks_html(data.get("blocks"), region, SESSION_REGIONS)
            for region in SESSION_REGIONS
        }
        # Cash generated by sales = expected - opening float - paid in + paid out.
        data["cash_sales"] = round_float(
            data["expected_cash"] - data["opening_float"] - data["cash_in"] + data["cash_out"],
            rounding=rounding,
        )
        return data


class PosCashMove(Model):
    """A cash drawer paid-in / paid-out during a session (feeds the cash reconciliation)."""

    _verbose_name = "Cash Move"
    _name_field = "reason"

    session = ManyToOne(
        "RegisterSession", related_name="cash_moves", required=True, on_delete="CASCADE", description="Session"
    )
    kind = Selection(choices=["In", "Out"], default="In", max_length=5, description="Direction")
    amount = Monetary(default=0.0, currency_field="currency", description="Amount")
    # Defaults to the company's own base currency — the amounts on this record are
    # held in it, and a blank leaves every Monetary here with no currency to render
    # or convert against. A caller that means another currency simply passes one.
    currency = ManyToOne(
        "Currency",
        related_name="pos_cash_moves",
        on_delete="SET NULL",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )
    reason = Char(max_length=255, description="Reason")
