# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float
from datetime import datetime


class SaleOrderGiftCard(Model):
    """A gift card tendered against a sales order, and how much of it was spent.

    A card can part-pay several orders and an order can draw on several cards, so the
    amount lives here rather than on either side.
    """

    _verbose_name = "Order Gift Card Payment"
    _name_field = "gift_card"
    _order_by = ["created_date DESC"]

    # === Links ===
    order = ManyToOne(
        "SaleOrder",
        related_name="applied_gift_cards",
        required=True,
        on_delete="CASCADE",
        description="Order",
    )
    gift_card = ManyToOne(
        "GiftCard",
        related_name="order_applications",
        required=True,
        on_delete="RESTRICT",
        description="Gift Card",
    )

    # === Amount ===
    amount = Monetary(
        description="Amount",
        required=True,
        hint="Amount to use from this gift card",
        currency_field="currency",
    )
    # Currency the amount is expressed in — the order's.
    currency = ManyToOne(
        "Currency",
        related_name="sale_order_gift_cards_currency",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )

    # The customer payment this card's spend was recorded as — set once, on confirmation.
    payment = ManyToOne(
        "Payment",
        related_name="gift_card_applications",
        on_delete="SET NULL",
        clone=False,
        description="Payment",
    )

    # === Timestamps ===
    created_date = Datetime(
        description="Applied On",
        default=lambda self: utc_now(),
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="sale_order_gift_cards",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )

    async def record_payment(self):
        """Book this card's spend as a customer payment towards the order.

        A gift card used on an order is the customer PAYING — with money the company was
        already holding for them on the gift-card liability. Until this existed the card
        was drawn down and nothing reached the books: the invoice raised from the order
        stayed open for the card's share, and the liability the card's sale credited was
        never relieved.

        Recorded the way every other payment taken before an invoice is: a posted customer
        payment linked to the order, which the invoice raised from that order allocates
        automatically when it posts. Its journal is the gift-card book, so it debits the
        same liability account a card spent at the register does (`GiftCard.liability_account`).
        """
        if self.payment_id or not self.amount:
            return self.payment
        await self.fetch_related("order", "order__contact", "order__currency", "order__company", "gift_card")
        order = self.order
        GiftCard = get_model("GiftCard")
        # Confirming the order is what spends the card; the person confirming need not be
        # an accounting user, so the payment it implies is posted on the system's authority.
        with elevate():
            journal = await GiftCard.redemption_journal(order.company_id)
            payment = (await get_model("Payment").create(
                type="Receive",
                partner_type="Customer",
                contact=order.contact_id,
                journal=journal.id,
                company=order.company_id,
                currency=order.currency_id,
                total_amount=self.amount,
                memo=t("Gift card {code} — {order}", code=self.gift_card.code, order=order.name),
                sale_order=order.id,
            ))[0]
            await payment.post()
            await type(self).update([self], payment=payment.id)
        return payment

    async def settled_an_invoice(self):
        """Whether the payment this card's spend was booked as has already paid an invoice."""
        if not self.payment_id:
            return False
        payment = await get_model("Payment").filter(id=self.payment_id).first()
        if not payment or payment.state != "Posted":
            return False
        await payment.fetch_related("currency")
        unallocated = await payment.unallocated_amount(in_currency=payment.currency)
        rounding = payment.currency.rounding if payment.currency else 0.01
        return float(unallocated) < float(payment.total_amount) - rounding / 2

    async def reverse_payment(self):
        """Undo this card's spend when its order is cancelled: void the payment it was booked
        as and put the amount back on the card.

        The ONE way back, and safe to run twice: it acts only while the spend is still
        recorded (`payment` set) and clears it when done, so a cancelled order that is reset
        and confirmed again spends the card afresh. Voiding the payment rather than leaving it
        is the point — left posted, the card's value would sit on the customer's account as a
        credit AND be back on the card, owed twice.
        """
        if not self.payment_id:
            return
        await self.fetch_related("order", "gift_card", "payment")
        with elevate():
            if self.payment and self.payment.state == "Posted":
                await self.payment.cancel()
            await self.gift_card.restore_balance(
                self.amount, order=self.order,
                description=t("Order {name} cancelled", name=self.order.name),
            )
            await type(self).update([self], payment=None)

    async def reduce_by(self, cut, description=None):
        """Take `cut` off what this card paid on its order, and put it back on the card.

        A posted payment cannot change its amount, so the one this spend was booked as is
        voided and the spend is booked again at what the card now pays — the card's own
        ledger moves only by `cut`. A card left paying nothing is no longer applied at all.
        """
        await self.fetch_related("order", "order__currency", "gift_card", "payment")
        rounding = self.order.currency.rounding if self.order.currency else 0.01
        remaining = round_float(self.amount - cut, rounding=rounding)
        with elevate():
            if self.payment_id:
                if self.payment and self.payment.state == "Posted":
                    await self.payment.cancel()
                await self.gift_card.restore_balance(cut, order=self.order, description=description)
            if remaining <= 0:
                await type(self).delete([self])
                return
            had_payment = bool(self.payment_id)
            await type(self).update([self], amount=remaining, payment=None)
        if had_payment:
            await self.record_payment()
