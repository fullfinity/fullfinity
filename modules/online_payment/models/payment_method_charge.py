# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_money


class PaymentMethodCharge(Model):
    """A per-company fee-recovery rule for one payment-method type.

    The driver is cost recovery — the merchant configures a rate per method to match
    what that method costs them (card interchange, ACH fee, …). Each row is independent
    and can be a **Surcharge** (adds a card fee) or a **Discount** (price break for a
    cheap method like bank/ACH). The two are legally distinct — a surcharge on cards is
    regulated (and banned outright in the EU/UK and on US debit), whereas a discount for
    paying by bank is always allowed — so the merchant picks the framing per row.

    Company-level (not per-gateway): a customer shouldn't pay a different fee based on
    which acquirer routes the payment. Availability is still gated by the gateways —
    the config only surfaces methods some enabled provider actually offers
    (see `PaymentIntegration.payment_methods`).
    """

    _verbose_name = "Payment Method Charge"

    company = ManyToOne(
        "Company",
        related_name="payment_method_charges",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    method_type = Selection(
        # Readable values — they flow to dispatch (matched against
        # PaymentIntegration.payment_methods()), the config UI, and the frontend.
        choices=["Card", "Bank Account (ACH)", "Wallet"],
        required=True,
        max_length=40,
        description="Payment Method",
        hint="The method this rule applies to. Only methods your enabled gateways offer "
        "take effect.",
    )
    kind = Selection(
        choices=["Surcharge", "Discount"],
        default="Surcharge",
        required=True,
        max_length=20,
        description="Type",
        hint="Surcharge = add a fee to this method (regulated — cards only, never US "
        "debit). Discount = reduce the price for this method (always allowed).",
    )
    percent = Float(
        default=0.0,
        description="Percent",
        hint="Percentage of the amount (e.g. 3 for 3%).",
    )
    currency = ManyToOne(
        "Currency",
        related_name="payment_method_charges",
        store=False,
        related_field="company__currency",
        on_delete="SET NULL",
        description="Currency",
    )
    fixed = Monetary(
        default=0.0,
        description="Fixed Amount",
        currency_field="currency",
        hint="A flat amount added/subtracted on top of the percentage.",
    )
    label = Char(
        max_length=100,
        description="Customer Label",
        hint="What the customer sees on the line, e.g. 'Card processing fee' or "
        "'Bank payment discount'. Defaults to a generic label.",
        searchable=True,
    )
    active = Boolean(default=True, description="Active")

    _unique_together = [("company", "method_type")]

    async def get_display_name(self):
        for record in self:
            record.display_name = f"{record.kind}: {record.method_type}"

    def adjustment_for(self, amount: float, currency=None) -> dict:
        """The signed adjustment for paying `amount` (in `currency`) via this method: a
        POSITIVE amount for a surcharge, NEGATIVE for a discount. Returns {"amount", "rate",
        "label"}, stated to `currency`'s own step (a dinar's fils, whole yen).

        A discount is clamped so it can never exceed the amount (no negative total)."""
        if not self.active:
            return {"amount": 0.0, "rate": 0.0, "label": None}
        amount = round_money(float(amount or 0), currency)
        magnitude = round_money(amount * (float(self.percent) / 100.0) + float(self.fixed), currency)
        if magnitude <= 0:
            return {"amount": 0.0, "rate": self.percent, "label": None}
        if self.kind == "Discount":
            magnitude = min(magnitude, amount)  # never discount below zero
            adjustment = -magnitude
            default_label = "Discount"
        else:
            adjustment = magnitude
            default_label = "Card fee"
        return {
            "amount": round_money(adjustment, currency),
            "rate": self.percent,
            "label": self.label or default_label,
        }
