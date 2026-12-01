# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import currency_display_dict
from fullfinity.engine.utils import money_is_zero, round_float
from datetime import date as date_type, timedelta


class BankReconciliationData(Model):
    """
    Transient model for the Bank Reconciliation client action.
    Serves statement lines, candidate payments, and matching logic.
    """

    _verbose_name = "Bank Reconciliation"
    _transient = True

    journal = ManyToOne(
        "Journal",
        related_name="bank_reconciliation_data_records",
        description="Bank Journal",
        on_delete="SET NULL",
    )
    date_from = Date(description="From")
    date_to = Date(description="To")
    company = ManyToOne(
        "Company",
        related_name="bank_reconciliation_data_records",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
    async def action_get_data(self):
        """
        Return statement lines and candidate payments for matching.
        """
        env = env_ctx.get()
        journal_id = self.journal_id
        if not journal_id:
            return {"lines": [], "candidates": [], "summary": {}}

        company_id = self.company_id

        # Fetch statement lines
        line_filters = {"statement__journal__eq": journal_id}
        if self.date_from:
            line_filters["date__gte"] = self.date_from
        if self.date_to:
            line_filters["date__lte"] = self.date_to

        BankStatementLine = get_model("BankStatementLine")
        raw_lines = (
            await BankStatementLine.filter(**line_filters)
            .order_by("date DESC", "id DESC")
            .prefetch_related("contact", "payment", "account", "currency", "entry", "matched_entry")
            .all()
        )

        lines = []
        for line in raw_lines:
            lines.append(
                {
                    "id": line.id,
                    "date": line.date.isoformat() if line.date else "",
                    "description": line.description or "",
                    "reference": line.reference or "",
                    "amount": float(line.amount),
                    "status": line.status or "Unmatched",
                    "contact_id": line.contact.id if line.contact else None,
                    "contact_name": line.contact.display_name if line.contact else "",
                    "payment_id": line.payment.id if line.payment else None,
                    "payment_number": line.payment.number if line.payment else "",
                    "account_id": line.account.id if line.account else None,
                    "account_name": line.account.display_name if line.account else "",
                    # The entry a categorized line posted — what the detail panel names
                    # when the line was categorized rather than matched to a payment.
                    "entry_number": (
                        line.entry.number if line.entry and not line.payment
                        else line.matched_entry.number if line.matched_entry else ""
                    ),
                    # The whole currency (symbol, its side, its decimals) — the screen formats
                    # money through the one shared formatter, which needs all three.
                    "currency": currency_display_dict(line.currency),
                }
            )

        # Fetch candidate payments (posted, with unreconciled bank JEL)
        candidates = await self._get_candidates(env, journal_id, company_id)

        # Summary
        matched = sum(1 for l in lines if l["status"] == "Matched")
        total = len(lines)

        return {
            "lines": lines,
            "candidates": candidates,
            "summary": {
                "total_lines": total,
                "matched_count": matched,
                "unmatched_count": total - matched,
            },
        }

    async def _get_candidates(self, env, journal_id, company_id):
        """
        Get candidate payments for matching.
        These are posted payments on this journal that haven't been matched to statement lines.
        """
        Payment = get_model("Payment")

        filters = {
            "journal": journal_id,
            "state": "Posted",
        }
        if company_id:
            filters["company"] = company_id

        payments = (
            await Payment.filter(**filters).order_by("date DESC").prefetch_related("contact", "currency", "entry").all()
        )

        # Filter to only payments NOT already matched to a statement line
        BankStatementLine = get_model("BankStatementLine")
        matched_payment_ids_rows = (
            await BankStatementLine.filter(payment__isnull=False, statement__journal__eq=journal_id)
            .values_list("payment", flat=True)
            .all()
        )
        matched_payment_ids = set(matched_payment_ids_rows or [])

        candidates = []
        for p in payments:
            if p.id in matched_payment_ids:
                continue
            candidates.append(
                {
                    "id": p.id,
                    "number": p.number or "",
                    "date": p.date.isoformat() if p.date else "",
                    "amount": float(p.total_amount),
                    "type": p.type,
                    "contact_id": p.contact.id if p.contact else None,
                    "contact_name": p.contact.display_name if p.contact else "",
                    "memo": p.memo or "",
                    "currency": currency_display_dict(p.currency),
                }
            )

        return candidates

    @Model.client_callable
    async def action_auto_match(self):
        """
        Auto-match statement lines to payments using a 3-pass algorithm:
        1. Exact amount + same contact
        2. Reference match (statement ref contains payment number)
        3. Exact amount only (no contact required)

        Returns count of matches made.
        """
        env = env_ctx.get()
        journal_id = self.journal_id
        if not journal_id:
            return {"matched": 0}

        company_id = self.company_id

        # Get unmatched statement lines
        line_filters = {"statement__journal__eq": journal_id, "status__eq": "Unmatched"}
        if self.date_from:
            line_filters["date__gte"] = self.date_from
        if self.date_to:
            line_filters["date__lte"] = self.date_to

        BankStatementLine = get_model("BankStatementLine")
        unmatched_lines = await BankStatementLine.filter(**line_filters).prefetch_related("contact").all()

        if not unmatched_lines:
            return {"matched": 0}

        # Get candidate payments (none is fine: pass 4 matches entries without one)
        candidates = await self._get_candidate_payments(env, journal_id, company_id)

        # What each payment moved the bank by, in the bank's own currency — what the
        # statement line shows (`_payment_bank_amount`).
        journal = await get_model("Journal").filter(id=journal_id).prefetch_related("default_account", "currency").first()
        bank_amounts = {payment.id: await self._payment_bank_amount(payment, journal) for payment in candidates}
        # "The same amount" is a difference that is nothing in the bank's own currency — not
        # within a fixed cent, which matched a dinar line to a payment 9 fils away.
        await self.fetch_related("company", "company__currency")
        bank_currency = (journal.currency if journal else None) or (self.company.currency if self.company else None)

        def same_amount(a, b):
            return money_is_zero(a - b, bank_currency)

        matched_count = 0
        used_payment_ids = set()
        matched_line_ids = set()

        # Pass 1: Exact amount + same contact
        for line in unmatched_lines:
            if line.id in matched_line_ids:
                continue
            line_amount = float(line.amount)
            line_contact_id = line.contact.id if line.contact else None
            if not line_contact_id:
                continue
            for payment in candidates:
                if payment.id in used_payment_ids:
                    continue
                pay_contact_id = payment.contact.id if payment.contact else None
                if pay_contact_id != line_contact_id:
                    continue
                pay_amount = bank_amounts[payment.id]
                if same_amount(line_amount, pay_amount):
                    await self._do_match(line, payment)
                    used_payment_ids.add(payment.id)
                    matched_line_ids.add(line.id)
                    matched_count += 1
                    break

        # Pass 2: Reference match (statement ref/desc contains payment number)
        for line in unmatched_lines:
            if line.id in matched_line_ids:
                continue
            search_text = f"{line.reference or ''} {line.description or ''}".lower()
            if not search_text.strip():
                continue
            for payment in candidates:
                if payment.id in used_payment_ids:
                    continue
                pay_number = (payment.number or "").lower()
                if not pay_number or pay_number == "new":
                    continue
                pay_amount = bank_amounts[payment.id]
                line_amount = float(line.amount)
                if pay_number in search_text and same_amount(line_amount, pay_amount):
                    await self._do_match(line, payment)
                    used_payment_ids.add(payment.id)
                    matched_line_ids.add(line.id)
                    matched_count += 1
                    break

        # Pass 3: Exact amount only (no contact match required)
        for line in unmatched_lines:
            if line.id in matched_line_ids:
                continue
            line_amount = float(line.amount)
            for payment in candidates:
                if payment.id in used_payment_ids:
                    continue
                pay_amount = bank_amounts[payment.id]
                if same_amount(line_amount, pay_amount):
                    await self._do_match(line, payment)
                    used_payment_ids.add(payment.id)
                    matched_line_ids.add(line.id)
                    matched_count += 1
                    break

        # Pass 4: what moved the bank without a payment — a till's card takings, a payroll
        # run's salaries — matched to the entry that booked it, by exact amount, nearest
        # date first.
        remaining = [line for line in unmatched_lines if line.id not in matched_line_ids]
        if remaining:
            entries = await self._get_candidate_entries(journal_id, company_id, bank_currency)
            used_entry_ids = set()
            for line in remaining:
                best = None
                for entry, movement in entries:
                    if entry.id in used_entry_ids or not same_amount(float(line.amount), movement):
                        continue
                    gap = abs((entry.date - line.date).days) if entry.date and line.date else 0
                    if best is None or gap < best[0]:
                        best = (gap, entry)
                if best is not None:
                    await line.match_to_entry(best[1].id)
                    used_entry_ids.add(best[1].id)
                    matched_count += 1

        return {"matched": matched_count}

    async def _get_candidate_entries(self, journal_id, company_id, currency):
        """[(entry, movement)] — posted entries that moved this journal's bank account with
        no payment behind them and no statement line matched to them yet."""
        journal = await get_model("Journal").filter(id=journal_id).prefetch_related("default_account").first()
        if not journal or not journal.default_account:
            return []
        where = Q(account=journal.default_account.id) & Q(entry__state="Posted")
        if company_id:
            where &= Q(company=company_id)
        items = await get_model("JournalEntryLine").filter(where).prefetch_related("entry").all()
        movements = {}
        entries = {}
        for item in items:
            movements[item.entry_id] = movements.get(item.entry_id, 0.0) + float(item.debit) - float(item.credit)
            entries[item.entry_id] = item.entry
        ids = list(entries)
        if not ids:
            return []
        paid = set(await get_model("Payment").filter(entry__in=ids).values_list("entry", flat=True).all())
        StatementLine = get_model("BankStatementLine")
        own = set(await StatementLine.filter(entry__in=ids).values_list("entry", flat=True).all())
        matched = set(
            await StatementLine.filter(matched_entry__in=ids).values_list("matched_entry", flat=True).all()
        )
        skip = paid | own | matched
        return [
            (entries[entry_id], round(movement, 6))
            for entry_id, movement in movements.items()
            if entry_id not in skip and not money_is_zero(movement, currency)
        ]

    async def _get_candidate_payments(self, env, journal_id, company_id):
        """Get posted payments on this journal not already linked to a statement line."""
        Payment = get_model("Payment")
        BankStatementLine = get_model("BankStatementLine")

        filters = {"journal": journal_id, "state": "Posted"}
        if company_id:
            filters["company"] = company_id

        payments = await Payment.filter(**filters).prefetch_related("contact", "currency").all()

        matched_ids_rows = (
            await BankStatementLine.filter(payment__isnull=False, statement__journal__eq=journal_id)
            .values_list("payment", flat=True)
            .all()
        )
        matched_ids = set(matched_ids_rows or [])

        return [p for p in payments if p.id not in matched_ids]

    async def _payment_bank_amount(self, payment, journal):
        """What ``payment`` moved the bank by, as the bank's statement shows it.

        A payment in the bank's own currency moved it by its amount. One in another currency
        (a customer paying a euro invoice into a dollar account) did not: the bank credited
        the converted amount, which is what the payment's entry booked on the bank's
        account. Comparing the statement line with the payment's own euro figure meant such
        a payment could never be auto-matched."""
        if journal is not None and journal.currency_id:
            bank_currency_id = journal.currency_id
        else:
            await payment.fetch_related("company")
            bank_currency_id = payment.company.currency_id if payment.company else None
        if payment.currency_id in (None, bank_currency_id) or not payment.entry_id or journal is None:
            return self._payment_sign_amount(payment)
        # The cash leg: on the bank account itself, or on the outstanding account the
        # payment parked it in until the statement clears it.
        Line = get_model("JournalEntryLine")
        lines = await Line.filter(entry=payment.entry_id, account=journal.default_account_id).all() \
            if journal.default_account_id else []
        if not lines:
            await journal.fetch_related("payment_debit_account", "payment_credit_account")
            outstanding_account = (journal.payment_debit_account if payment.type == "Receive"
                                   else journal.payment_credit_account)
            outstanding = (
                outstanding_account.id if outstanding_account is not None
                and outstanding_account.type not in ("Receivable", "Payable") else None
            )
            lines = await Line.filter(entry=payment.entry_id, account=outstanding).all() if outstanding else []
        if not lines:
            return self._payment_sign_amount(payment)
        return round(sum(float(l.debit) - float(l.credit) for l in lines), 6)

    def _payment_sign_amount(self, payment):
        """Convert payment amount to bank statement sign convention.
        Receive = positive (deposit), Send = negative (withdrawal)."""
        amount = float(payment.total_amount)
        return amount if payment.type == "Receive" else -amount

    async def _do_match(self, line, payment):
        """Match a statement line to a payment. Delegates to the statement line so
        the Outstanding→Bank clearing leg is posted (when the payment used the
        outstanding-funds flow)."""
        await line.match_to_payment(payment.id)

    @Model.client_callable
    async def action_match(self, statement_line_id=None, payment_id=None, difference_account_id=None,
                           document_id=None):
        """Manually match a statement line to a payment — or to an open invoice or bill
        (`document_id`), which records the payment the line is and matches it.

        `difference_account_id` optionally overrides the account used to absorb any
        bank-charge / FX gap between the statement line and the payment.
        """
        if statement_line_id and document_id and not payment_id:
            return await self._match_document(statement_line_id, document_id)
        if not statement_line_id or not payment_id:
            raise UserError("Both statement line and payment must be specified.")

        env = env_ctx.get()
        line = await get_model("BankStatementLine").filter(id=statement_line_id).first()
        if not line:
            raise MissingError("Statement line not found.")
        if line.status == "Matched":
            raise UserError("This line is already matched.")

        payment = await get_model("Payment").filter(id=payment_id).prefetch_related("contact").first()
        if not payment:
            raise MissingError("Payment not found.")
        if payment.state != "Posted":
            raise UserError("Can only match to posted payments.")

        await line.match_to_payment(payment_id, difference_account_id)
        return {"success": True}

    async def _match_document(self, statement_line_id, document_id):
        """Record the bank line as a payment of the open document, then match the line to
        that payment — the same payment "Record Payment" on the document makes, dated the
        day the bank moved, through this statement's journal, for exactly what the bank
        moved (converted to the document's currency when they differ). Less than is due
        leaves the rest open; more stays with the contact as credit."""
        line = await get_model("BankStatementLine").filter(id=statement_line_id).prefetch_related(
            "statement", "currency").first()
        if not line:
            raise MissingError(t("Statement line not found."))
        if line.status == "Matched":
            raise UserError(t("This line is already matched."))
        document = await get_model("FinancialDocument").filter(id=document_id).prefetch_related(
            "currency", "company").first()
        if not document:
            raise MissingError(t("Document not found."))
        if document.state != "Posted" or document.total_due <= 0:
            raise UserError(t("{document} has nothing left to pay.", document=document.display_name))
        if (document.settling_payment_side()[0] == "Receive") != (line.amount > 0):
            raise UserError(t(
                "A deposit can only settle an invoice or a vendor's debit note, and a withdrawal "
                "a bill or a customer's credit note — {document} goes the other way.",
                document=document.display_name,
            ))
        if not line.statement or not line.statement.journal_id:
            raise UserError(t("This line's statement has no bank journal."))

        amount = abs(float(line.amount))
        if document.currency_id and line.currency_id and document.currency_id != line.currency_id:
            amount = await get_model("CurrencyRate").convert(
                amount, line.currency_id, document.currency_id, document.company_id,
                as_of_date=line.date, required=True,
            )
        if document.currency:
            amount = round_float(amount, rounding=document.currency.rounding)

        Wizard = get_model("RecordPaymentWizard")
        wizard = await Wizard.new({
            "financial_document": document.id,
            "invoice_number": document.number or "",
            "invoice_total": document.total_amount,
            "amount_due": document.total_due,
            "amount": amount,
            "date": line.date,
            "journal": line.statement.journal_id,
            "currency": document.currency_id,
            "memo": line.reference or line.description or "",
        })
        # The rate on the day the bank moved, answered by the wizard itself.
        await wizard.update_exchange_rate()
        await wizard.action_confirm()

        payment = await get_model("Payment").filter(
            financial_document=document.id, journal=line.statement.journal_id, state="Posted",
        ).order_by("id DESC").first()
        await line.match_to_payment(payment.id)
        return {"success": True}

    @Model.client_callable
    async def action_unmatch(self, statement_line_id=None):
        """Unmatch a statement line."""
        if not statement_line_id:
            raise UserError("No statement line specified.")

        env = env_ctx.get()
        line = await get_model("BankStatementLine").filter(id=statement_line_id).first()
        if not line:
            raise MissingError("Statement line not found.")

        await line.action_unmatch()
        return {"success": True}

    @Model.client_callable
    async def action_categorize(self, statement_line_id=None, account_id=None, contact_id=None):
        """Categorize an unmatched line directly (creates journal entry)."""
        if not statement_line_id:
            raise UserError("No statement line specified.")
        if not account_id:
            raise UserError("Please select a category account.")

        env = env_ctx.get()
        line = await get_model("BankStatementLine").filter(id=statement_line_id).first()
        if not line:
            raise MissingError("Statement line not found.")

        if contact_id:
            line.contact = contact_id
        line.account = account_id
        await line.save()
        await line.action_post()
        return {"success": True}

    # What a candidate earns toward its score (out of 100). Only a candidate that is
    # PLAUSIBLY this money is scored at all — see `_plausible_match`.
    _SCORE_AMOUNT = 50      # exactly the line's amount (a near one earns up to 20)
    _SCORE_NEAR_AMOUNT = 20
    _SCORE_CONTACT = 25     # the line's own contact
    _SCORE_REFERENCE = 15   # its number/reference appears in the bank's text
    _SCORE_DATE = 10        # dated close to the line (falls to nothing over 30 days)
    _PENALTY_OTHER_CONTACT = 15  # names someone other than the line does

    def _plausible_match(self, line, bank_currency, signed_amount, contact_id, on_date, references):
        """Score a candidate for ``line``, or None when it cannot plausibly be this money.

        Plausible means it moves money the same way AND at least one of: it is exactly the
        line's amount, it belongs to the line's contact, or its number/reference is in the
        bank's text. Closeness in amount and date only RANK what is plausible — they used to
        admit candidates on their own, so a payment a quarter of the line's size from another
        customer, dated near it, was offered as a 26% match.
        """
        line_amount = float(line.amount)
        if not line_amount:
            return None
        # `signed_amount` is None when it cannot be stated in the bank's currency (no rate
        # on file): its direction is known, its amount simply cannot be compared.
        if signed_amount is not None and (line_amount > 0) != (signed_amount > 0):
            return None
        same_amount = signed_amount is not None and money_is_zero(line_amount - signed_amount, bank_currency)
        line_contact_id = line.contact_id
        same_contact = bool(line_contact_id and contact_id and line_contact_id == contact_id)
        other_contact = bool(line_contact_id and contact_id and line_contact_id != contact_id)
        text = f"{line.reference or ''} {line.description or ''}".lower()
        referenced = any(ref and ref.lower() in text for ref in references)
        if not (same_amount or same_contact or referenced):
            return None

        if same_amount:
            score = self._SCORE_AMOUNT
        elif signed_amount is None:
            score = 0
        else:
            closeness = 1 - min(abs(line_amount - signed_amount) / abs(line_amount), 1)
            score = closeness * self._SCORE_NEAR_AMOUNT
        if same_contact:
            score += self._SCORE_CONTACT
        if other_contact:
            score -= self._PENALTY_OTHER_CONTACT
        if referenced:
            score += self._SCORE_REFERENCE
        if line.date and on_date:
            days = abs((line.date - on_date).days)
            if days <= 30:
                score += (1 - days / 30) * self._SCORE_DATE
        return max(1, min(100, round(score)))

    @staticmethod
    def _references(*values):
        """The texts a bank line may quote a candidate by — too short a one (a bare "12")
        would be found inside unrelated text, so it does not count."""
        return [v for v in values if v and v.lower() != "new" and len(v) >= 4]

    @Model.client_callable
    async def action_get_suggestions(self, statement_line_id=None):
        """Ranked candidates for one statement line: posted payments on its journal not
        matched yet, and open invoices/bills it could be the settlement of. Each is
        `{key, kind, id, …, score}`; `kind` is "Payment" or "Document" and says which id
        `action_match` takes."""
        if not statement_line_id:
            return {"suggestions": []}

        env = env_ctx.get()
        line = (
            await get_model("BankStatementLine")
            .filter(id=statement_line_id)
            .prefetch_related("contact", "statement", "statement__journal", "currency")
            .first()
        )
        if not line or line.status == "Matched":
            return {"suggestions": []}

        journal = line.statement.journal if line.statement else None
        if journal is None:
            return {"suggestions": []}
        await journal.fetch_related("default_account", "currency")
        company_id = line.company_id or self.company_id
        bank_currency = line.currency

        scored = []
        for payment in await self._get_candidate_payments(env, journal.id, company_id):
            await payment.fetch_related("currency")
            signed = await self._payment_bank_amount(payment, journal)
            score = self._plausible_match(
                line, bank_currency, signed, payment.contact_id, payment.date,
                self._references(payment.number),
            )
            if score is None:
                continue
            scored.append({
                "key": f"payment-{payment.id}",
                "kind": "Payment",
                "id": payment.id,
                "number": payment.number or "",
                "date": payment.date.isoformat() if payment.date else "",
                "amount": float(payment.total_amount),
                "signed_amount": signed,
                "type": payment.type,
                "contact_id": payment.contact_id,
                "contact_name": payment.contact.display_name if payment.contact else "",
                "memo": payment.memo or "",
                "currency": currency_display_dict(payment.currency),
                "score": score,
            })

        for document, signed in await self._get_candidate_documents(line, company_id):
            score = self._plausible_match(
                line, bank_currency, signed, document.contact_id, document.due_date or document.date,
                self._references(document.number, document.reference),
            )
            if score is None:
                continue
            scored.append({
                "key": f"document-{document.id}",
                "kind": "Document",
                "id": document.id,
                "number": document.number or "",
                "date": (document.due_date or document.date).isoformat() if (document.due_date or document.date) else "",
                "amount": float(document.total_due),
                # Matching records a payment of exactly what the bank moved, so the match
                # itself leaves no difference to book: what the bank moved beyond the amount
                # due stays with the contact as credit, what fell short stays open on it.
                "signed_amount": float(line.amount),
                "type": document.type,
                "contact_id": document.contact_id,
                "contact_name": document.contact.display_name if document.contact else "",
                "memo": document.reference or "",
                "currency": currency_display_dict(document.currency),
                "score": score,
            })

        scored.sort(key=lambda s: (-s["score"], s["key"]))
        return {"suggestions": scored[:20]}

    async def _get_candidate_documents(self, line, company_id):
        """[(document, signed amount due in the bank's currency)] — the posted invoices,
        bills and notes still open that the line's direction can settle: a deposit settles
        a customer invoice or a vendor's debit note, a withdrawal a vendor bill or a
        customer's credit note."""
        FinancialDocument = get_model("FinancialDocument")
        receiving = float(line.amount) > 0
        where = Q(state="Posted", payment_status__in=["Unpaid", "Partially Paid"], total_due__gt=0)
        if company_id:
            where &= Q(company=company_id)
        documents = await FinancialDocument.filter(where).prefetch_related("contact", "currency").all()
        CurrencyRate = get_model("CurrencyRate")
        result = []
        for document in documents:
            if (document.settling_payment_side()[0] == "Receive") != receiving:
                continue
            due = float(document.total_due)
            if document.currency_id and line.currency_id and document.currency_id != line.currency_id:
                due = await CurrencyRate.convert(
                    due, document.currency_id, line.currency_id, document.company_id,
                    as_of_date=line.date, required=False,
                )
            if due is None:
                # No rate to compare amounts by — still offered on its contact or reference.
                result.append((document, None))
                continue
            result.append((document, due if receiving else -due))
        return result
