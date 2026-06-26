from datetime import date, datetime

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

    name = Char(max_length=50, default="New", description="Reference", clone=False)
    register = ManyToOne(
        "PosRegister", related_name="sessions", required=True, on_delete="RESTRICT", description="Register"
    )
    cashier = ManyToOne("User", related_name="pos_sessions", on_delete="SET NULL", description="Cashier")
    company = ManyToOne(
        "Company",
        related_name="pos_sessions",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    currency = ManyToOne("Currency", related_name="pos_sessions", on_delete="SET NULL", description="Currency")

    state = Selection(
        choices=["Opening", "Open", "Closing", "Closed"],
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

    sales = OneToMany("PosSale", related_name="session", description="Sales")
    cash_moves = OneToMany("PosCashMove", related_name="session", description="Cash Moves")

    async def create(cls, records):
        Company = get_model("Company")
        Register = get_model("PosRegister")
        for rec in records:
            # A session books to its register's company (multi-company: not the
            # operating user's), with the currency of that company.
            if not rec.get("company") and rec.get("register"):
                rid = rec["register"].id if hasattr(rec["register"], "id") else rec["register"]
                reg = await Register.filter(id=rid).first()
                if reg:
                    rec["company"] = reg.company_id
            if not rec.get("currency") and rec.get("company"):
                cid = rec["company"].id if hasattr(rec["company"], "id") else rec["company"]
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
                await s.update(name=f"{code}/{n:04d}")
        return result

    async def action_open(self, opening_float=0.0, cashier=None):
        """Open the session with a counted opening float."""
        if self.state != "Opening":
            raise UserError("Only a session in 'Opening' can be opened.")
        vals = {"state": "Open", "opening_float": opening_float, "opened_at": datetime.now()}
        if cashier is not None:
            vals["cashier"] = cashier.id if hasattr(cashier, "id") else cashier
        await self.update(**vals)
        return self

    async def open_for(cls, register_id, opening_float=0.0, cashier_id=None):
        """UI helper: return the register's open session, or open a new one."""
        register = await get_model("PosRegister").filter(id=register_id).first()
        if not register:
            raise MissingError(f"Register {register_id} not found.")
        existing = await cls.filter(register=register_id, state="Open").first()
        if existing:
            return {"id": existing.id, "name": existing.name, "state": existing.state}
        session = await cls.create(register=register_id)
        await session.action_open(opening_float=opening_float, cashier=cashier_id)
        return {"id": session.id, "name": session.name, "state": session.state}

    async def close_ui(cls, session_id, counted_cash=0.0):
        """UI helper: close a session and return its Z report."""
        session = await cls.filter(id=session_id).first()
        if not session:
            raise MissingError(f"Session {session_id} not found.")
        await session.action_close(counted_cash=counted_cash)
        return await session.report()

    async def x_report(cls, session_id):
        """Mid-shift X report for an open session (read-only — does not close the till)."""
        session = await cls.filter(id=session_id).first()
        if not session:
            raise MissingError(f"Session {session_id} not found.")
        return await session.report()

    async def cash_move(cls, session_id, kind, amount, reason=None):
        """UI helper: record a drawer paid-in / paid-out on an open session."""
        if kind not in ("In", "Out"):
            raise UserError("Cash move kind must be 'In' or 'Out'.")
        if not amount or float(amount) <= 0:
            raise UserError("Enter a cash amount greater than zero.")
        session = await cls.filter(id=session_id).first()
        if not session:
            raise MissingError(f"Session {session_id} not found.")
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
        """Count tenders, compute over/short, and post one balanced summary entry."""
        if self.state != "Open":
            raise UserError("Only an open session can be closed.")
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
        if not register.sales_account:
            raise UserError("Register has no sales account configured.")
        inv_ar_account_id = (
            register.invoice_journal.default_account.id
            if register.invoice_journal and register.invoice_journal.default_account
            else None
        )

        # --- aggregate the session's completed sales ---
        tender_totals = {}  # journal_id -> {"account": id, "amount": x, "is_cash": bool}
        ar_totals = {}  # (receivable_account_id, customer_id) -> Dr amount (on-account)
        invoiced_ar = {}  # (receivable_account_id, customer_id) -> Cr amount (settles invoice)
        cash_account_id = None
        net_total = 0.0
        gift_card_net = 0.0  # gift cards sold -> liability, not income
        tip_total = 0.0  # tips collected -> liability (owed to staff), not income
        rounding_total = 0.0
        tax_by_account = {}

        for sale in self.sales or []:
            if sale.state != "Done":
                continue
            await sale.fetch_related(
                "lines",
                "tenders",
                "tenders__tender_type",
                "tenders__tender_type__journal",
                "tenders__tender_type__journal__default_account",
                "customer",
                "customer__parent",
                "invoice",
            )
            invoiced = bool(sale.invoice_id)
            # Accounting contact: commercial parent for a Person (mirrors
            # FinancialDocument.post_document), so a person's balance sits on their company.
            cust = sale.customer
            acct_contact_id = sale.customer_id
            if cust and cust.parent and cust.entity_type == "Person":
                acct_contact_id = cust.parent.id

            if not invoiced:
                # Revenue recognized here. (For invoiced sales the invoice books it.)
                rounding_total += sale.rounding_diff or 0
                for line in sale.lines or []:
                    if line.creates_gift_card:
                        gift_card_net += line.subtotal or 0  # -> liability, not income
                        continue
                    net_total += line.subtotal or 0
                    for acct_id, amt in (await line.tax_distribution()).items():
                        tax_by_account[acct_id] = tax_by_account.get(acct_id, 0.0) + amt

            for tender in sale.tenders or []:
                tt = tender.tender_type
                journal = tt.journal if tt else None
                account = journal.default_account if journal else None
                if not journal or not account:
                    raise UserError(f"Tender '{tt.name if tt else '?'}' has no journal/account.")
                # A tip is extra money received on top of the goods amount: it raises the
                # debit to the tender (the actual sum collected) and is credited to the tip
                # liability below — never to income or the invoice/receivable.
                tip = tender.tip or 0
                tip_total += tip
                if tt.kind == "Customer Account":
                    # On account: customer owes -> Dr receivable per customer (incl. tip).
                    if not acct_contact_id:
                        raise UserError(f"Sale {sale.name}: on-account tender needs a customer.")
                    ar_totals[(account.id, acct_contact_id)] = ar_totals.get((account.id, acct_contact_id), 0.0) + (
                        (tender.amount or 0) + tip
                    )
                    continue
                slot = tender_totals.setdefault(
                    journal.id, {"account": account.id, "amount": 0.0, "is_cash": tt.is_cash}
                )
                slot["amount"] += (tender.amount or 0) + tip
                if tt.is_cash:
                    cash_account_id = account.id
                if invoiced and inv_ar_account_id and acct_contact_id:
                    # This payment settles the invoice -> Cr receivable to offset.
                    invoiced_ar[(inv_ar_account_id, acct_contact_id)] = invoiced_ar.get(
                        (inv_ar_account_id, acct_contact_id), 0.0
                    ) + (tender.amount or 0)

        cash_collected = sum(s["amount"] for s in tender_totals.values() if s["is_cash"])
        cash_in = sum(m.amount or 0 for m in (self.cash_moves or []) if m.kind == "In")
        cash_out = sum(m.amount or 0 for m in (self.cash_moves or []) if m.kind == "Out")
        expected_cash = round_float((self.opening_float or 0) + cash_collected + cash_in - cash_out, rounding=rounding)
        cash_diff = round_float((counted_cash or 0) - expected_cash, rounding=rounding)

        # --- build the balanced summary entry ---
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(
            date=date.today(),
            journal=register.sale_journal.id,
            state="Draft",
            reference=f"POS {self.name}",
            currency=self.currency.id if self.currency else None,
        )
        label = f"POS {self.name}"
        lines = []

        def _line(account_id, debit, credit):
            lines.append(
                {
                    "entry": entry.id,
                    "account": account_id,
                    "contact": None,
                    "label": label,
                    "debit": debit,
                    "credit": credit,
                    "amount_currency": None,
                }
            )

        def dr(account_id, amount):
            # Sign-aware: a negative debit (e.g. a refund leg) becomes a credit, so the
            # same aggregation handles sales and refunds in one session.
            amount = round_float(amount, rounding=rounding)
            _line(account_id, amount, 0.0) if amount >= 0 else _line(account_id, 0.0, -amount)

        def cr(account_id, amount):
            amount = round_float(amount, rounding=rounding)
            _line(account_id, 0.0, amount) if amount >= 0 else _line(account_id, -amount, 0.0)

        for slot in tender_totals.values():
            if round_float(slot["amount"], rounding=rounding) != 0:
                dr(slot["account"], slot["amount"])
        # On-account tenders: Dr receivable per customer (contact set) — sign-aware.
        for (account_id, customer_id), amount in ar_totals.items():
            amount = round_float(amount, rounding=rounding)
            if amount == 0:
                continue
            debit, credit = (amount, 0.0) if amount >= 0 else (0.0, -amount)
            lines.append(
                {
                    "entry": entry.id,
                    "account": account_id,
                    "contact": customer_id,
                    "label": label,
                    "debit": debit,
                    "credit": credit,
                    "amount_currency": None,
                }
            )
        # Invoiced sales: the payment settles the invoice -> Cr receivable per customer.
        for (account_id, customer_id), amount in invoiced_ar.items():
            amount = round_float(amount, rounding=rounding)
            if amount == 0:
                continue
            debit, credit = (0.0, amount) if amount >= 0 else (-amount, 0.0)
            lines.append(
                {
                    "entry": entry.id,
                    "account": account_id,
                    "contact": customer_id,
                    "label": label,
                    "debit": debit,
                    "credit": credit,
                    "amount_currency": None,
                }
            )
        if round_float(net_total, rounding=rounding) != 0:
            cr(register.sales_account.id, net_total)
        if round_float(gift_card_net, rounding=rounding) != 0:
            if not register.gift_card_account:
                raise UserError("A gift card was sold but the register has no gift-card liability account.")
            cr(register.gift_card_account.id, gift_card_net)
        if round_float(tip_total, rounding=rounding) != 0:
            if not register.tip_account:
                raise UserError("Tips were collected but the register has no tip liability account.")
            cr(register.tip_account.id, tip_total)
        for acct_id, amt in tax_by_account.items():
            if round_float(amt, rounding=rounding) != 0:
                cr(acct_id, amt)
        # cash rounding: rounded_total - exact total collected = small gain/loss
        rdiff = round_float(rounding_total, rounding=rounding)
        if rdiff != 0 and register.cash_difference_account:
            (cr if rdiff > 0 else dr)(register.cash_difference_account.id, abs(rdiff))
        # cash over/short: physical count vs expected
        if cash_diff != 0 and register.cash_difference_account and cash_account_id:
            if cash_diff > 0:  # overage
                dr(cash_account_id, cash_diff)
                cr(register.cash_difference_account.id, cash_diff)
            else:  # shortage
                cr(cash_account_id, -cash_diff)
                dr(register.cash_difference_account.id, -cash_diff)

        if lines:
            await JournalEntryLine.create(lines)
            await entry.post()

        await self.update(
            state="Closed",
            closing_cash_counted=counted_cash,
            expected_cash=expected_cash,
            cash_difference=cash_diff,
            closed_at=datetime.now(),
            entry=entry.id if lines else None,
        )
        return self

    async def report(self):
        """X/Z report data — sale/refund counts, net/tax/gross, tender and tax
        breakdowns, and cash reconciliation. Read-only: safe mid-session (X) or at
        close (Z)."""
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
            if (sale.total or 0) < 0 or sale.is_refund:
                refund_count += 1
            else:
                sale_count += 1
            net += sale.subtotal or 0
            tax += sale.tax_total or 0
            gross += sale.total or 0
            await sale.fetch_related("tenders", "tenders__tender_type", "lines", "lines__taxes")
            for t in sale.tenders or []:
                tname = t.tender_type.name if t.tender_type else "?"
                tenders[tname] = tenders.get(tname, 0.0) + (t.amount or 0)
                if t.tender_type and t.tender_type.is_cash:
                    cash_collected += t.amount or 0
            for line in sale.lines or []:
                line_taxes = list(line.taxes or [])
                if not line_taxes:
                    continue
                share = (line.tax_amount or 0) / len(line_taxes)
                for tx in line_taxes:
                    taxes[tx.name] = taxes.get(tx.name, 0.0) + share

        cash_in = sum(m.amount or 0 for m in (self.cash_moves or []) if m.kind == "In")
        cash_out = sum(m.amount or 0 for m in (self.cash_moves or []) if m.kind == "Out")
        expected_cash = round_float((self.opening_float or 0) + cash_collected + cash_in - cash_out, rounding=rounding)

        def rnd(d):
            return {k: round_float(v, rounding=rounding) for k, v in d.items()}

        return {
            "session": self.name,
            "state": self.state,
            "cashier": self.cashier.name if self.cashier else None,
            "sale_count": sale_count,
            "refund_count": refund_count,
            "net": round_float(net, rounding=rounding),
            "tax": round_float(tax, rounding=rounding),
            "gross": round_float(gross, rounding=rounding),
            "tenders": rnd(tenders),
            "taxes": rnd(taxes),
            "opening_float": self.opening_float or 0.0,
            "cash_in": round_float(cash_in, rounding=rounding),
            "cash_out": round_float(cash_out, rounding=rounding),
            "expected_cash": expected_cash,
            "counted_cash": self.closing_cash_counted or 0.0,
            "cash_difference": self.cash_difference or 0.0,
        }


class PosCashMove(Model):
    """A cash drawer paid-in / paid-out during a session (feeds the cash reconciliation)."""

    _verbose_name = "Cash Move"

    session = ManyToOne(
        "RegisterSession", related_name="cash_moves", required=True, on_delete="CASCADE", description="Session"
    )
    kind = Selection(choices=["In", "Out"], default="In", max_length=5, description="Direction")
    amount = Monetary(default=0.0, currency_field="currency", description="Amount")
    currency = ManyToOne("Currency", related_name="pos_cash_moves", on_delete="SET NULL", description="Currency")
    reason = Char(max_length=255, description="Reason")
