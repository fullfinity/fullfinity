# SPDX-License-Identifier: Apache-2.0
"""Paid-booking behaviour bolted onto Appointment.

A paid appointment is created Draft (holding its slot via the base double-booking
guard), gets a SaleOrder with a taxed service line, and returns a pay link. The
slot stays held until payment confirms the order (``SaleOrderAppointments
._on_order_confirmed`` flips the appointment to Confirmed) or the hold reaper
releases it. Cancelling a paid, captured booking refunds it through the gateway.
Tax, checkout, gateway redirect and the payment→confirm chain are all reused from
sales/online_payment — nothing here re-implements payment mechanics.
"""

from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *


class AppointmentEcommerce(Model):
    __inherit__ = "Appointment"

    sale_order = ManyToOne(
        "SaleOrder", related_name="appointments", on_delete="SET NULL", description="Order",
    )
    sale_order_line = ManyToOne(
        "SaleOrderLine", related_name="appointments", on_delete="SET NULL", description="Order Line",
    )

    async def requires_payment(self):
        await self.fetch_related("appointment_type")
        t = self.appointment_type
        return bool(t and (t.price) > 0)

    async def reservation_result(self):
        if not await self.requires_payment():
            return await super().reservation_result()
        order = await self._ensure_sale_order()
        base = await super().reservation_result()
        base["state"] = self.state
        base["needs_payment"] = True
        base["pay_url"] = await self._start_payment(order)
        return base

    async def _ensure_sale_order(self):
        if self.sale_order_id:
            await self.fetch_related("sale_order")
            if self.sale_order:
                return self.sale_order
        await self.fetch_related("appointment_type", "company")
        t = self.appointment_type
        product = await t._ensure_product()
        variant = await get_model("ProductVariant").filter(product=product.id).order_by("id ASC").first()

        company = self.company
        await company.fetch_related("currency")
        currency = company.currency or await get_model("Currency").filter().order_by("id ASC").first()

        order = (await get_model("SaleOrder").create([{
            "state": "Quote",
            "origin": "Appointment",
            "contact": self.customer_id,
            "company": self.company_id,
            "currency": currency.id if currency else None,
        }]))[0]

        await product.fetch_related("sale_taxes")
        line_vals = {
            "order": order.id,
            "product_variant": variant.id if variant else None,
            "quantity": 1,
            "unit_price": t.price,
            "description": f"{t.name} — {self._local_display()}",
        }
        if product.sale_taxes:
            line_vals["taxes"] = [["set", [tx.id for tx in product.sale_taxes]]]
        line = (await get_model("SaleOrderLine").create([line_vals]))[0]
        await self.update(sale_order=order.id, sale_order_line=line.id)
        return order

    async def _start_payment(self, order):
        """Start a gateway payment for the order and return the redirect URL the guest
        is sent to. On success the gateway returns to the booking's manage page and the
        order auto-confirms (which confirms this appointment)."""
        await order.fetch_related("currency", "company", "contact")
        amount = float(order.total)
        manage = f"/book/manage/{self.public_token}"
        if amount <= 0:
            await self.action_confirm()
            return manage

        Integration = get_model("Integration")
        currency_name = order.currency.name if order.currency else ""
        quotes = await Integration.quote_payment_methods(amount, currency_name)
        if not quotes:
            raise UserError("No payment methods are configured. Please contact us to complete your booking.")
        q = quotes[0]
        integrations = await Integration.get_payment_integrations()
        integration = next((i for i in integrations if i.id == q["integration_id"]), None)
        if integration is None:
            raise UserError("No payment methods are available right now.")

        base_url = (await get_param("base_url")) or ""
        PaymentTransaction = get_model("PaymentTransaction")
        with elevate():
            txn = (await PaymentTransaction.create([{
                "integration": integration.id,
                "document_model": "SaleOrder",
                "document_id": order.id,
                "amount": amount,
                "currency": order.currency.id if order.currency else None,
                "contact": order.contact.id if order.contact else None,
                "company": order.company.id if order.company else None,
                "return_path": manage,
            }]))[0]
            await txn.apply_method_charge(q["method_type"])

        # Send the attendee to the checkout page, which presents whatever this gateway
        # needs. Starting the session here and reading a redirect out of it meant an
        # embedded or QR gateway fell through to the booking page instead: the attendee
        # was returned to "manage your booking" having never been asked to pay.
        return txn.checkout_url(base_url)

    async def _pre_cancel(self):
        """Refund a captured payment when a paid booking is cancelled (full refund:
        reverses the gateway charge and the reconciled accounting payment)."""
        await super()._pre_cancel()
        if not self.sale_order_id:
            return
        captured = await get_model("PaymentTransaction").filter(
            document_model="SaleOrder", document_id=self.sale_order_id,
            state__in=["Captured", "Partially Refunded"],
        ).all()
        for txn in captured:
            await txn.action_refund()

    async def cron_release_unpaid_holds(cls):
        """Cancel Draft bookings whose payment was never completed, releasing the held
        slot. Scoped to bookings with an unpaid (still-Quote) order past the hold window. One job
        per booking (`release_unpaid_hold_job`); returns how many it queued."""
        hold_minutes = await get_model("Configuration").get_config("appointments_hold_minutes")
        try:
            hold_minutes = int(hold_minutes)
        except (TypeError, ValueError):
            hold_minutes = 30
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=hold_minutes)
        stale = await cls.filter(
            Q(state="Draft") & Q(sale_order__isnull=False) & Q(created_date__lt=cutoff)
            & Q(sale_order__state="Quote")
        ).all()
        keys = {appt.id: f"appointment:{appt.id}" for appt in stale}
        waiting = await queued_job_keys(keys.values())
        queued = 0
        for appt in stale:
            if keys[appt.id] not in waiting:
                # One job per booking: cancelling can refund a payment and delete a synced
                # calendar event, and one booking's failure must not stop or undo the others'.
                await enqueue(appt.release_unpaid_hold_job, key=keys[appt.id], attempts=1)
                queued += 1
        return queued

    async def release_unpaid_hold_job(self):
        """Cancel this booking if its payment still was not completed — a background job."""
        await self.fetch_related("sale_order")
        if self.state == "Draft" and self.sale_order and self.sale_order.state == "Quote":
            await self.action_cancel(reason="Payment not completed in time")
