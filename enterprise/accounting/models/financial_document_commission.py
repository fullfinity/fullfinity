# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class FinancialDocumentCommission(Model):
    """Extends FinancialDocument to create salesperson commissions.

    The commission engine (CommissionPlan/CommissionRule/Commission) defines the
    configuration and calculation, but nothing previously fired it. This wires
    commission creation to the two configured triggers:

    - "Invoice Posted": when a customer invoice is posted.
    - "Invoice Paid": when a posted customer invoice becomes fully paid.

    "Invoice Paid" fires from the RECONCILIATION (see
    hook that method, which meant it never fired at all in normal use: the Record
    Payment wizard — the way a payment is actually taken — creates the Payment and
    Reconciliation itself and never calls ``register_payment``, and neither does
    applying a credit note or a gateway callback. Salespeople simply were not paid
    on the paid trigger.

    ``register_payment`` is still hooked below, because a caller that reconciles
    first and then calls it is a path the seam alone would miss. Both are safe to
    fire: ``_sync_commissions`` is idempotent per (invoice, plan).
    """

    __inherit__ = "FinancialDocument"

    async def post(self):
        result = await super().post()
        await self._sync_commissions("Invoice Posted")
        return result

    async def register_payment(self, payment_amount, payment_date):
        result = await super().register_payment(payment_amount, payment_date)
        if self.payment_status == "Paid":
            await self._sync_commissions("Invoice Paid")
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if vals.get("payment_status") == "Paid":
            for record in records:
                await record._sync_commissions("Invoice Paid")
        return result

    async def _sync_commissions(self, trigger):
        """Create commission records for this invoice for every active plan
        whose trigger matches and that covers the invoice's salesperson.

        Idempotent: skips any plan that already has a commission for this
        invoice, so it is safe to call more than once. Never blocks the caller
        (posting / payment) on a commission misconfiguration — but never hides one either:
        the work lands whole or not at all (savepoint), and a failure is written on the
        invoice. It used to go to the log alone, which is how a broken rule lookup produced
        no commission on any invoice, for anyone, without a word.
        """
        # Commissions are earned on customer invoices only.
        if self.type != "Customer Invoice":
            return

        try:
            async with savepoint():
                await self.fetch_related("user", "company")
                if not self.user:
                    return

                CommissionPlan = get_model("CommissionPlan")
                Commission = get_model("Commission")

                company_id = self.company.id if self.company else None
                plan_filter = Q(active=True) & Q(trigger_on=trigger) & Q(users__id__eq=self.user.id)
                if company_id:
                    plan_filter &= Q(company__id__eq=company_id) | Q(company__isnull=True)

                plans = await CommissionPlan.filter(plan_filter).all()

                for plan in plans:
                    amount = await plan.calculate_commission_for_invoice(self)
                    if not amount:
                        continue

                    # System-derived artifact: the salesperson posting/paying their
                    # own invoice has read-only access to Commission (create_perm is
                    # false for invoicing_user) and their reads are record-rule
                    # scoped to their own rows, so run both the idempotency check and
                    # the create under elevate — the commission must be recorded, and
                    # deduped, regardless of who triggered it.
                    # `elevate` lifts ACLs and record rules but NOT the company filter, and
                    # Commission is company-scoped — so for an invoice belonging to a company
                    # outside the reader's selection this dedupe check saw nothing and the
                    # create (an INSERT, filtered by nothing) recorded the commission a second
                    # time. Scope to the invoice's own company so the check can see its rows.
                    with elevate(), as_company(company_id):
                        # One commission per (invoice, plan).
                        already = await Commission.filter(
                            invoice__id__eq=self.id, plan__id__eq=plan.id
                        ).exists()
                        if already:
                            continue

                        await Commission.create(
                            invoice=self.id,
                            user=self.user.id,
                            plan=plan.id,
                            # In the company's currency, like the commission beside it.
                            base_amount=self.amount_company_currency,
                            commission_amount=amount,
                            # The rate actually earned on the base shown beside it. A plan
                            # may pay several rules (a percentage here, a fixed bonus
                            # there) on one invoice, so no single rule's rate is "the" rate
                            # — the effective one is, and it reconciles the two amounts.
                            rate=round(amount / self.amount_company_currency * 100, 4)
                            if self.amount_company_currency else 0.0,
                            company=company_id,
                        )
        except Exception as exc:
            logger.exception(
                "Failed to create commissions for invoice %s (trigger=%s)",
                self.id,
                trigger,
            )
            await self._commission_failed(exc)

    async def _commission_failed(self, exc):
        """Say on the invoice that its salesperson's commission was not recorded. Its own
        savepoint, so the note lands although the commission work was rolled back."""
        try:
            async with savepoint():
                env = env_ctx.get()
                await get_model("Message").create(
                    content=t(
                        "The sales commission for this invoice could not be recorded: {error}",
                        error=(str(exc) or t("an unexpected error"))[:300],
                    ),
                    model="FinancialDocument",
                    document=self.id,
                    message_type="Note",
                    author=env.user.contact if env.user else None,
                )
        except Exception:
            logger.exception("Could not record the commission failure on invoice %s", self.id)
