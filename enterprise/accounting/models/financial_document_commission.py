from fullfinity.engine.base import *


class FinancialDocumentCommission(Model):
    """Extends FinancialDocument to create salesperson commissions.

    The commission engine (CommissionPlan/CommissionRule/Commission) defines the
    configuration and calculation, but nothing previously fired it. This wires
    commission creation to the two configured triggers:

    - "Invoice Posted": when a customer invoice is posted.
    - "Invoice Paid": when a posted customer invoice becomes fully paid via
      ``register_payment``.

    Gateway/webhook payment paths that bypass ``register_payment`` do not yet
    fire the "Invoice Paid" trigger; the default "Invoice Posted" trigger is
    unaffected.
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

    async def _sync_commissions(self, trigger):
        """Create commission records for this invoice for every active plan
        whose trigger matches and that covers the invoice's salesperson.

        Idempotent: skips any plan that already has a commission for this
        invoice, so it is safe to call more than once. Never blocks the caller
        (posting / payment) on a commission misconfiguration.
        """
        # Commissions are earned on customer invoices only.
        if self.type != "Customer Invoice":
            return

        try:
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
                # One commission per (invoice, plan).
                already = await Commission.filter(invoice__id__eq=self.id, plan__id__eq=plan.id).exists()
                if already:
                    continue

                amount = await plan.calculate_commission_for_invoice(self)
                if not amount:
                    continue

                await Commission.create(
                    invoice=self.id,
                    user=self.user.id,
                    plan=plan.id,
                    base_amount=self.total_amount or 0.0,
                    commission_amount=amount,
                    company=company_id,
                )
        except Exception:
            logger.exception(
                "Failed to create commissions for invoice %s (trigger=%s)",
                self.id,
                trigger,
            )
