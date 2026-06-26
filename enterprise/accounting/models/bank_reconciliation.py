from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float, is_zero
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
            .prefetch_related("contact", "payment", "account", "currency")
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
                    "amount": float(line.amount or 0),
                    "status": line.status or "Unmatched",
                    "contact_id": line.contact.id if line.contact else None,
                    "contact_name": line.contact.display_name if line.contact else "",
                    "payment_id": line.payment.id if line.payment else None,
                    "payment_number": line.payment.number if line.payment else "",
                    "account_id": line.account.id if line.account else None,
                    "account_name": line.account.display_name if line.account else "",
                    "currency_symbol": line.currency.symbol if line.currency else "",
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
            .values_list("payment_id", flat=True)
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
                    "amount": float(p.total_amount or 0),
                    "type": p.type,
                    "contact_id": p.contact.id if p.contact else None,
                    "contact_name": p.contact.display_name if p.contact else "",
                    "memo": p.memo or "",
                    "currency_symbol": p.currency.symbol if p.currency else "",
                }
            )

        return candidates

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

        # Get candidate payments
        candidates = await self._get_candidate_payments(env, journal_id, company_id)
        if not candidates:
            return {"matched": 0}

        matched_count = 0
        used_payment_ids = set()
        matched_line_ids = set()

        # Pass 1: Exact amount + same contact
        for line in unmatched_lines:
            if line.id in matched_line_ids:
                continue
            line_amount = float(line.amount or 0)
            line_contact_id = line.contact.id if line.contact else None
            if not line_contact_id:
                continue
            for payment in candidates:
                if payment.id in used_payment_ids:
                    continue
                pay_contact_id = payment.contact.id if payment.contact else None
                if pay_contact_id != line_contact_id:
                    continue
                pay_amount = self._payment_sign_amount(payment)
                if abs(line_amount - pay_amount) < 0.01:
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
                pay_amount = self._payment_sign_amount(payment)
                line_amount = float(line.amount or 0)
                if pay_number in search_text and abs(line_amount - pay_amount) < 0.01:
                    await self._do_match(line, payment)
                    used_payment_ids.add(payment.id)
                    matched_line_ids.add(line.id)
                    matched_count += 1
                    break

        # Pass 3: Exact amount only (no contact match required)
        for line in unmatched_lines:
            if line.id in matched_line_ids:
                continue
            line_amount = float(line.amount or 0)
            for payment in candidates:
                if payment.id in used_payment_ids:
                    continue
                pay_amount = self._payment_sign_amount(payment)
                if abs(line_amount - pay_amount) < 0.01:
                    await self._do_match(line, payment)
                    used_payment_ids.add(payment.id)
                    matched_line_ids.add(line.id)
                    matched_count += 1
                    break

        return {"matched": matched_count}

    async def _get_candidate_payments(self, env, journal_id, company_id):
        """Get posted payments on this journal not already linked to a statement line."""
        Payment = get_model("Payment")
        BankStatementLine = get_model("BankStatementLine")

        filters = {"journal": journal_id, "state": "Posted"}
        if company_id:
            filters["company"] = company_id

        payments = await Payment.filter(**filters).prefetch_related("contact").all()

        matched_ids_rows = (
            await BankStatementLine.filter(payment__isnull=False, statement__journal__eq=journal_id)
            .values_list("payment_id", flat=True)
            .all()
        )
        matched_ids = set(matched_ids_rows or [])

        return [p for p in payments if p.id not in matched_ids]

    def _payment_sign_amount(self, payment):
        """Convert payment amount to bank statement sign convention.
        Receive = positive (deposit), Send = negative (withdrawal)."""
        amount = float(payment.total_amount or 0)
        return amount if payment.type == "Receive" else -amount

    async def _do_match(self, line, payment):
        """Match a statement line to a payment."""
        line.payment = payment
        line.status = "Matched"
        if not line.contact and payment.contact:
            line.contact = payment.contact
        await line.save()

    async def action_match(self, statement_line_id=None, payment_id=None):
        """Manually match a statement line to a payment."""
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

        await self._do_match(line, payment)
        return {"success": True}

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

    async def action_get_suggestions(self, statement_line_id=None):
        """
        Get ranked match suggestions for a specific statement line.
        Returns candidates sorted by confidence score.
        """
        if not statement_line_id:
            return {"suggestions": []}

        env = env_ctx.get()
        line = (
            await get_model("BankStatementLine")
            .filter(id=statement_line_id)
            .prefetch_related("contact", "statement", "statement__journal", "currency")
            .first()
        )
        if not line:
            return {"suggestions": []}

        journal_id = line.statement.journal.id if line.statement and line.statement.journal else None
        if not journal_id:
            return {"suggestions": []}

        company_id = self.company_id
        candidates = await self._get_candidate_payments(env, journal_id, company_id)

        line_amount = float(line.amount or 0)
        line_contact_id = line.contact.id if line.contact else None
        line_date = line.date
        search_text = f"{line.reference or ''} {line.description or ''}".lower()

        scored = []
        for payment in candidates:
            score = 0
            pay_amount = self._payment_sign_amount(payment)
            pay_contact_id = payment.contact.id if payment.contact else None

            # Amount match (0-50 points)
            if line_amount != 0:
                ratio = 1 - min(abs(line_amount - pay_amount) / abs(line_amount), 1)
                score += ratio * 50

            # Contact match (0-25 points)
            if line_contact_id and pay_contact_id and line_contact_id == pay_contact_id:
                score += 25

            # Date proximity (0-15 points, within 30 days)
            if line_date and payment.date:
                days_diff = abs((line_date - payment.date).days)
                if days_diff <= 30:
                    score += (1 - days_diff / 30) * 15

            # Reference match (0-10 points)
            pay_number = (payment.number or "").lower()
            if pay_number and pay_number != "new" and pay_number in search_text:
                score += 10

            if score > 5:  # Only include candidates with meaningful score
                scored.append(
                    {
                        "id": payment.id,
                        "number": payment.number or "",
                        "date": payment.date.isoformat() if payment.date else "",
                        "amount": float(payment.total_amount or 0),
                        "signed_amount": pay_amount,
                        "type": payment.type,
                        "contact_id": pay_contact_id,
                        "contact_name": payment.contact.display_name if payment.contact else "",
                        "memo": payment.memo or "",
                        "score": round(score),
                    }
                )

        scored.sort(key=lambda x: x["score"], reverse=True)
        return {"suggestions": scored[:20]}
