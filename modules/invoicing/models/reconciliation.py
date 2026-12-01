# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import money_is_zero, money_step, round_float, round_money
from datetime import date as date_type


class Reconciliation(Model):
    _verbose_name = "Reconciliation"
    # `state` has one value — a match exists or it doesn't. A match is undone by DELETING it
    # (unreconciling), which a freeze would refuse, and its exchange entry is linked after
    # creation. Nothing locks.
    _controlled_edits = []

    debit_line = ManyToOne(
        "JournalEntryLine",
        related_name="matched_debits",
        required=True,
        description="Debit Line",
        on_delete="CASCADE",
    )
    credit_line = ManyToOne(
        "JournalEntryLine",
        related_name="matched_credits",
        required=True,
        description="Credit Line",
        on_delete="CASCADE",
    )
    # Matching transaction — created internally, not on a form. Derive the company
    # from the matched line so it's scoped for isolation without a creation-code change.
    company = ManyToOne(
        "Company",
        related_name="reconciliations",
        description="Company",
        related_field="debit_line__company",
        on_delete="CASCADE",
    )
    amount = Monetary(
        description="Reconciled Amount",
        required=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="reconciliations",
        description="Currency",
        on_delete="SET NULL",
        # Every settlement path passes the currency it settled in; this covers one that
        # does not, so the matched amount is never shown without one.
        default=lambda self: get_company_currency(self),
    )
    # How much of the DOCUMENT's own currency this match settled — set by the settlement
    # that made it (0 for an exchange-difference leg, which moves no money). What a foreign
    # document still owes is its total less these: read back from the company-currency share
    # instead it is a cent off whenever a company cent is worth more than half a document
    # cent. Blank on a match made without it (an older one, a manual match); that document
    # then falls back to the share.
    amount_currency = Monetary(
        nullable=True,
        description="Amount (Document Currency)",
        currency_field="currency",
        hint="What this match settled in the foreign document's own currency",
    )
    exchange_rate = Float(
        description="Exchange Rate at Reconciliation",
        default=1.0,
        precision=10,
        hint="Rate used when reconciling multi-currency transactions",
    )
    date = Date(
        description="Reconciliation Date",
        default=date_type.today,
    )
    state = Selection(
        choices=["Matched"],
        description="State",
        default="Matched",
    )
    # The realized exchange-difference entry this settlement booked, when it booked one on
    # its own (`post_exchange_difference`). The difference exists only because these two
    # lines settle each other, so it must go when they stop doing so — without the link,
    # cancelling the payment left the difference posted and reconciled against the
    # document, which then reopened short by exactly that amount.
    exchange_entry = ManyToOne(
        "JournalEntry",
        related_name="exchange_for_reconciliations",
        description="Exchange Difference Entry",
        on_delete="SET NULL",
    )

    async def get_display_name(self):
        # No name of its own — it just links a debit and credit line; identify by date.
        for record in self:
            record.display_name = (
                t("Reconciliation {date}", date=readable_date(record.date))
                if record.date else t("Reconciliation")
            )

    async def create(cls, records):
        # A reconciliation says "this debit and this credit settle each other". That is
        # only true of two lines on ONE account, in ONE company, one a debit and one a
        # credit — anything else is not a settlement but a pair of balances that both stay
        # open while the documents read Paid. Every path that matches lines (the payment
        # wizard, applying a payment, matching, bank clearing) passes through here, so the
        # rule is enforced once rather than trusted to each of them.
        JournalEntryLine = get_model("JournalEntryLine")
        wanted = set()
        for record in records:
            for key in ("debit_line", "credit_line"):
                value = record.get(key)
                wanted.add(value if isinstance(value, int) else value.id if value else None)
        wanted.discard(None)
        lines = {
            line.id: line
            for line in await JournalEntryLine.filter(id__in=list(wanted)).prefetch_related("account").all()
        }
        for record in records:
            ids = []
            for key in ("debit_line", "credit_line"):
                value = record.get(key)
                ids.append(value if isinstance(value, int) else value.id if value else None)
            debit_line, credit_line = lines.get(ids[0]), lines.get(ids[1])
            if not debit_line or not credit_line:
                raise ValidationError(t("A reconciliation needs an existing debit line and credit line."))
            if debit_line.account_id != credit_line.account_id:
                raise ValidationError(
                    t(
                        "{debit} and {credit} are on different accounts ({debit_account} and "
                        "{credit_account}), so they cannot settle each other.",
                        debit=debit_line.label,
                        credit=credit_line.label,
                        debit_account=debit_line.account.display_name if debit_line.account else "",
                        credit_account=credit_line.account.display_name if credit_line.account else "",
                    )
                )
            if debit_line.company_id != credit_line.company_id:
                raise ValidationError(
                    t(
                        "{debit} and {credit} belong to different companies, so they cannot "
                        "settle each other.",
                        debit=debit_line.label,
                        credit=credit_line.label,
                    )
                )
            if debit_line.debit - debit_line.credit <= 0:
                raise ValidationError(
                    t("{line} is not a debit, so it cannot be matched as one.", line=debit_line.label)
                )
            if credit_line.credit - credit_line.debit <= 0:
                raise ValidationError(
                    t("{line} is not a credit, so it cannot be matched as one.", line=credit_line.label)
                )

        # Never settle more than is open on either line. The lines are locked first, so two
        # settlements of one line at the same moment take turns and the second sees what the
        # first left: eight payments recorded together used to settle one invoice eight
        # times over, leaving it Unpaid with seven times its total "due". Read through the
        # one answer to "what is open" (JournalEntryLine.open_amounts), and charged for every
        # record in this batch as it goes, since none of them is written yet.
        open_amounts = await JournalEntryLine.open_amounts(list(wanted), lock=True)
        # An overshoot is an overshoot only when it is money in the company's currency —
        # what two rounded amounts can differ by is under half its smallest unit.
        with elevate():
            currencies = {
                company.id: company.currency
                for company in await get_model("Company")
                .filter(id__in=list({line.company_id for line in lines.values()}))
                .prefetch_related("currency")
                .all()
            }
        for record in records:
            amount = record.get("amount") or 0.0
            for key in ("debit_line", "credit_line"):
                value = record.get(key)
                line_id = value if isinstance(value, int) else value.id
                line = lines[line_id]
                currency = currencies.get(line.company_id)
                excess = amount - open_amounts.get(line_id, 0.0)
                if excess > 0 and not money_is_zero(excess, currency):
                    raise ValidationError(t(
                        "{line} has {open} left to settle, so {amount} cannot be matched against "
                        "it — it may have just been settled by someone else.",
                        line=line.label, open=format_monetary(open_amounts.get(line_id, 0.0), currency, locale=await ambient_number_locale()),
                        amount=format_monetary(amount, currency, locale=await ambient_number_locale())))
                open_amounts[line_id] = open_amounts.get(line_id, 0.0) - amount
        return await super().create(records)

    async def delete(cls, records):
        # A settlement that booked its own exchange difference takes it along when it is
        # undone: once no reconciliation is left that the difference belongs to, the
        # difference entry is unmatched and cancelled, and the document reopens at the
        # amount it really owes rather than short by the difference.
        exchange_entry_ids = {r.exchange_entry_id for r in records if r.exchange_entry_id}
        own_ids = {r.id for r in records}
        result = await super().delete(records)
        if exchange_entry_ids:
            await cls._unwind_exchange_entries(exchange_entry_ids, own_ids)
        return result

    async def _unwind_exchange_entries(cls, entry_ids, deleted_ids):
        """Cancel each exchange-difference entry in `entry_ids` that no surviving
        reconciliation still belongs to, unmatching its lines first."""
        JournalEntry = get_model("JournalEntry")
        with elevate():
            for entry in await JournalEntry.filter(id__in=list(entry_ids)).prefetch_related("lines").all():
                still_owned = await cls.filter(
                    Q(exchange_entry=entry.id) & ~Q(id__in=list(deleted_ids))
                ).exists()
                if still_owned:
                    continue
                line_ids = [line.id for line in (entry.lines or [])]
                if line_ids:
                    matches = await cls.filter(
                        Q(debit_line__in=line_ids) | Q(credit_line__in=line_ids)
                    ).all()
                    if matches:
                        await cls.delete(matches)
                if entry.state == "Posted":
                    await entry.cancel()

    @Model.validate("amount")
    async def validate_amount(self):
        """Ensure reconciliation amount is positive."""
        if self.amount is not None and self.amount <= 0:
            raise UserError("Reconciliation amount must be greater than zero.")

    # ------------------------------------------------------------------
    # Realized exchange difference
    # ------------------------------------------------------------------
    #
    # A document is booked into the company's books at the rate of ITS date; the money that
    # settles it is booked at the rate of the SETTLEMENT date. When those differ, so do the
    # two company-currency figures, and the gap is a realized gain or loss — real profit or
    # loss, recognised the moment the settlement posts.
    #
    # It lives here, on the model that represents "these two lines settle each other",
    # because that is where the difference arises and because both settlement doors reach
    # it: the payment wizard, which builds one entry carrying both rates and so needs only
    # the P&L leg, and applying an already-posted payment to an already-posted document,
    # where the gap has nowhere to ride and needs a balanced entry of its own.
    #
    # Every step is a method so a localization or a customer can extend it through
    # `__inherit__` — a different materiality threshold, a different journal, netting the
    # difference somewhere other than the currency_exchange_* roles.

    async def clearance(cls, document, amount, document_rate, company_rounding, may_close=True):
        """What settling `amount` (in the DOCUMENT's currency) clears off `document`'s
        control lines, in company currency — THE one answer every settlement path uses.

        Normally `amount` at the document's rate, rounded. But a settlement that CLOSES the
        document (nothing left owing in its own currency) clears exactly what the control
        lines still carry: paid in parts, each part rounds on its own, and the parts can clear
        a fils/cent more or less than the document booked — leaving it on the document as a
        stray debit, or on the payment/credit as a phantom credit to the customer. That
        leftover is a realised exchange difference, so it belongs to the closing settlement:
        the caller books `settled value − clearance` as its difference. An excess beyond what
        is owed stays open on the payer's side, valued at the document's rate. `may_close=False`
        (a write-off clears the rest itself) keeps the plain conversion."""
        plain = round_float(amount * document_rate, rounding=company_rounding)
        if not may_close:
            return plain
        with elevate():
            doc = await get_model("FinancialDocument").filter(id=document.id).prefetch_related("currency").first()
            if not doc or not doc.entry_id:
                return plain
            JournalEntryLine = get_model("JournalEntryLine")
            control = await JournalEntryLine.filter(
                Q(entry=doc.entry_id) & Q(account__type__in=["Receivable", "Payable"])
            ).all()
            booked = sum(abs(line.debit - line.credit) for line in control)
            if not booked:
                return plain
            still_open = sum((await JournalEntryLine.open_amounts([line.id for line in control])).values())
        # What it owes in its own currency — the same answer its form shows.
        FinancialDocument = get_model("FinancialDocument")
        await doc.fetch_related("company", "company__currency")
        settled = None
        if doc.company and doc.company.currency and doc.currency_id != doc.company.currency.id:
            settled = (await FinancialDocument.foreign_settled(
                {doc.id: [line.id for line in control]}
            )).get(doc.id)
        owing = FinancialDocument.due_in_own_currency(
            float(doc.total_amount), still_open, booked, money_step(doc.currency), settled
        )
        half_unit = money_step(doc.currency) / 2
        if amount - owing < -half_unit:
            return plain  # a part payment: the document stays open
        excess = amount - owing if amount - owing >= half_unit else 0.0
        return round_float(
            still_open + round_float(excess * document_rate, rounding=company_rounding),
            rounding=company_rounding,
        )

    async def share_out_foreign(cls, matches, document):
        """Record what each of `matches` (made by one settlement of `document`) settled in
        the document's own currency, so that the matches against ONE paying line — a
        payment's, a credit application's, a write-off's — add up EXACTLY to what that line
        applied: each takes its share of the line's foreign amount, rounded, and the last the
        remainder. Rounded match by match, a 1,000.01 payment over three instalments came to
        1,000.00. A line not used up (an overpayment kept as credit) keeps the plain shares;
        a line in another currency records none (the document falls back)."""
        if not matches:
            return
        await document.fetch_related("currency", "company", "company__currency", "entry", "entry__lines")
        own = {line.id for line in (document.entry.lines or [])} if document.entry else set()
        step = money_step(document.currency)
        company_currency = document.company.currency if document.company else None
        by_line = {}
        for match in matches:
            other = match.credit_line_id if match.debit_line_id in own else match.debit_line_id
            by_line.setdefault(other, []).append(match)
        JournalEntryLine = get_model("JournalEntryLine")
        with elevate():
            lines = {line.id: line for line in await JournalEntryLine.filter(id__in=list(by_line)).all()}
            still_open = await JournalEntryLine.open_amounts(list(by_line))
            for line_id, group in by_line.items():
                line = lines.get(line_id)
                if line is None:
                    continue
                if line.currency_id != document.currency_id:
                    values = [None] * len(group)
                else:
                    foreign = abs(float(line.amount_currency or 0.0))
                    balance = abs(float(line.debit) - float(line.credit))
                    values = [
                        round_float(foreign * float(m.amount) / balance, rounding=step) if balance else 0.0
                        for m in group
                    ]
                    if foreign and money_is_zero(still_open.get(line_id, 0.0), company_currency):
                        values[-1] = round_float(foreign - sum(values[:-1]), rounding=step)
                for match, value in zip(group, values):
                    await cls.update([match], amount_currency=value)

    async def realized_difference(
        cls, applied_amount, settlement_rate, document_rate, company_rounding=0.01
    ):
        """The company-currency difference realized by settling `applied_amount`.

        `applied_amount` is in the DOCUMENT's currency and both rates are quoted against it
        (1 unit of document currency = N units of company currency), so this subtracts two
        valuations of the same foreign amount. Signed: positive means the settlement was
        worth more in company currency than the document carried.

        Quoting both rates against the document's currency is what makes the cross-currency
        case fall out for free — paying a dollar invoice in euros still values what was
        applied at the dollar rate of the settlement date, which is what the document's
        control account is carrying.
        """
        settlement_value = round_float(applied_amount * settlement_rate, rounding=company_rounding)
        document_value = round_float(applied_amount * document_rate, rounding=company_rounding)
        # The difference of two rounded floats is not itself rounded (11.01 - 11.00 is
        # 0.009999999999999787), and this figure is posted as a journal line verbatim. Round
        # it to the company currency's step so the ledger carries exactly the fils/cents the
        # two valuations differ by — the same value both legs of the entry already imply.
        return round_float(settlement_value - document_value, rounding=company_rounding)

    async def is_exchange_gain(cls, difference, is_inbound):
        """Whether `difference` is a gain for this direction.

        Receiving more company currency than the receivable carried is a gain; paying out
        more than the payable carried is a loss. Same number, opposite meaning — which is
        why the direction is passed in rather than inferred from the sign.
        """
        return (difference > 0) if is_inbound else (difference < 0)

    async def exchange_account(cls, difference, is_inbound, company_id):
        """The P&L account a difference books to — the currency_exchange_* roles
        (Setup → Key Accounts), so no company is made to hand-pick one."""
        gain = await cls.is_exchange_gain(difference, is_inbound)
        return await get_model("Account").resolve_role(
            "currency_exchange_gain" if gain else "currency_exchange_loss",
            company_id=company_id,
        )

    async def exchange_gain_loss_line(
        cls, entry_id, difference, is_inbound, company_id, contact_id, label_reference
    ):
        """The P&L leg for a settlement entry that already carries both rates on its own
        legs. Returns JournalEntryLine vals — a gain is a CREDIT to the gain account, a
        loss a DEBIT to the loss account."""
        account = await cls.exchange_account(difference, is_inbound, company_id)
        gain = await cls.is_exchange_gain(difference, is_inbound)
        amount = abs(difference)
        return {
            "entry": entry_id,
            "account": account.id,
            "debit": 0.0 if gain else amount,
            "credit": amount if gain else 0.0,
            "label": f"Exchange {'gain' if gain else 'loss'} - {label_reference}",
            "contact": contact_id,
        }

    async def exchange_difference_journal(cls, company_id):
        """Where a standalone difference entry is booked: the company's Miscellaneous
        journal. An adjustment — not a sale, a purchase or a cash movement."""
        return await get_model("Journal").resolve_default(company_id, "Miscellaneous")

    async def post_exchange_difference(
        cls,
        *,
        difference,
        is_inbound,
        company_id,
        control_account_id,
        contact_id,
        currency_id,
        settlement_date,
        label_reference,
    ):
        """Post a standalone, balanced difference entry; return its control leg.

        The control leg carries the difference on the same receivable/payable account the
        settlement is stranding it on, so the caller can reconcile it against that residual
        and let the document close. It takes the side opposite the P&L leg — a debit on a
        gain, a credit on a loss — because that is the side that clears what is left. Its
        `amount_currency` is 0.0 on purpose: no foreign currency moved here, only its
        valuation changed.
        """
        journal = await cls.exchange_difference_journal(company_id)
        if not journal:
            raise UserError(
                t(
                    "This company has no Miscellaneous journal, so the exchange difference "
                    "on {reference} cannot be recorded. Add one in Setup.",
                    reference=label_reference,
                )
            )

        account = await cls.exchange_account(difference, is_inbound, company_id)
        gain = await cls.is_exchange_gain(difference, is_inbound)
        amount = abs(difference)
        label = f"Exchange {'gain' if gain else 'loss'} - {label_reference}"

        # The general ledger is admin-only; recording the difference is a trusted
        # side-effect of a settlement the acting user is already authorized to make.
        with elevate():
            entry = await get_model("JournalEntry").create(
                date=settlement_date,
                journal=journal.id,
                state="Draft",
                reference=label,
                currency=currency_id,
            )
            lines = await get_model("JournalEntryLine").create(
                [
                    # Control leg FIRST — it is what the caller reconciles with.
                    {
                        "entry": entry.id,
                        "account": control_account_id,
                        "debit": amount if gain else 0.0,
                        "credit": 0.0 if gain else amount,
                        "label": label,
                        "contact": contact_id,
                        "currency": currency_id,
                        "amount_currency": 0.0,
                    },
                    {
                        "entry": entry.id,
                        "account": account.id,
                        "debit": 0.0 if gain else amount,
                        "credit": amount if gain else 0.0,
                        "label": label,
                        "contact": contact_id,
                    },
                ]
            )
            await entry.post()

        return lines[0]

    async def close_exchange_residue(cls, document, settlement_recons, settlement_date):
        """Book what a foreign document's settlement leaves open in COMPANY currency once it
        is settled in its OWN currency; return the difference entry's control line, or None.

        Each settlement converts and rounds its own part: a euro invoice booked as 0.411
        dinars and paid in two halves at the same rate clears 0.205 twice, so its euros are
        all paid (it reads Paid) while 1 fils stays open on the receivable for good — on the
        aged balance, the statement and the follow-ups of a customer who owes nothing. That
        fils is a realised exchange difference, and is booked as one: a balanced entry on
        the currency_exchange_* roles whose control leg reconciles the residue.

        The entry belongs to this settlement (`settlement_recons` are stamped with it), so
        undoing the settlement cancels it, as it does `post_exchange_difference`'s."""
        JournalEntryLine = get_model("JournalEntryLine")
        with elevate():
            doc = await get_model("FinancialDocument").filter(id=document.id).prefetch_related(
                "currency", "company", "company__currency"
            ).first()
            if not doc or not doc.entry_id or not doc.currency or not doc.company:
                return None
            company_currency = doc.company.currency
            if company_currency is None or doc.currency.id == company_currency.id:
                return None  # a document in the company's own currency has no second rounding
            control = await JournalEntryLine.filter(
                Q(entry=doc.entry_id) & Q(account__type__in=["Receivable", "Payable"]) & Q(account__reconcile=True)
            ).all()
            if not control:
                return None
            open_amounts = await JournalEntryLine.open_amounts([line.id for line in control])
            signed = {
                line.id: open_amounts.get(line.id, 0.0) * (1 if line.debit - line.credit >= 0 else -1)
                for line in control
            }
            residue = sum(signed.values())
            booked = sum(abs(line.debit - line.credit) for line in control)
            if not booked or money_is_zero(residue, company_currency):
                return None
            # Still owed in the document's own currency: a partial payment, not a residue.
            due = float(doc.total_amount) * sum(open_amounts.values()) / booked
            if not money_is_zero(due, doc.currency):
                return None

            # The ledger's sign says what it is: a debit left over (less came in than was
            # booked) is a loss, a credit left over a gain — read as an inbound settlement,
            # the difference is what clears it.
            fx_line = await cls.post_exchange_difference(
                difference=-round_money(residue, company_currency),
                is_inbound=True,
                company_id=doc.company.id,
                control_account_id=control[0].account_id,
                contact_id=doc.contact_id,
                currency_id=doc.currency.id,
                settlement_date=settlement_date,
                label_reference=doc.number,
            )
            remaining = abs(round_money(residue, company_currency))
            for line in control:
                amount = min(remaining, open_amounts.get(line.id, 0.0))
                if money_is_zero(amount, company_currency) or line.account_id != fx_line.account_id:
                    continue
                d_line, c_line = (line, fx_line) if signed[line.id] > 0 else (fx_line, line)
                await cls.create(
                    debit_line=d_line.id, credit_line=c_line.id, amount=amount, date=settlement_date,
                    amount_currency=0.0,  # a valuation: no money moves
                )
                remaining -= amount
            await cls._belongs_to_settlement(fx_line.entry_id, settlement_recons)
            return fx_line

    async def _belongs_to_settlement(cls, entry_id, settlement_recons):
        """Tie exchange entry `entry_id` to the settlement made of `settlement_recons`, so
        undoing the settlement cancels it — ONE cancel path, however many entries it booked.

        A settlement match that carries no exchange entry yet is stamped with this one. A
        match that already carries one (the settlement booked a rate difference too) keeps
        it, and THAT entry's own matches are stamped with this one instead: undoing the
        settlement cancels the rate-difference entry, cancelling it deletes its matches, and
        deleting those cancels this entry in turn."""
        ids = [r.id for r in settlement_recons or []]
        if not ids:
            return
        current = await cls.filter(id__in=ids).all()
        targets = [r for r in current if not r.exchange_entry_id]
        owners = {r.exchange_entry_id for r in current if r.exchange_entry_id} - {entry_id}
        if owners:
            owner_lines = await get_model("JournalEntryLine").filter(entry__in=list(owners)).all()
            line_ids = [line.id for line in owner_lines]
            if line_ids:
                targets += [
                    r for r in await cls.filter(Q(debit_line__in=line_ids) | Q(credit_line__in=line_ids)).all()
                    if not r.exchange_entry_id
                ]
        if targets:
            await cls.update(targets, exchange_entry=entry_id)

    async def unlink(self):
        """Unlink and delete this reconciliation."""
        await self.delete()
