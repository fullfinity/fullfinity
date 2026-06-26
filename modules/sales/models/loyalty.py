"""Loyalty points — a cross-channel commerce primitive (POS, ecommerce, sales all
reuse it), modelled like Coupon/CouponTransaction: a card's balance is the signed sum
of its transactions.
"""

import uuid as uuid_lib
from datetime import datetime

from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class LoyaltyProgram(Model):
    _verbose_name = "Loyalty Program"
    _name_field = "name"
    _track = True

    name = Char(max_length=255, required=True, description="Name")
    active = Boolean(default=True, description="Active")
    company = ManyToOne(
        "Company",
        related_name="loyalty_programs",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    points_per_unit = Float(
        default=1.0,
        description="Points per Unit",
        hint="Points earned per unit of currency spent (net of tax).",
    )
    currency_per_point = Float(
        default=0.01,
        description="Value per Point",
        hint="Redemption value of one point, in company currency.",
    )
    min_redeem_points = Float(default=0.0, description="Minimum Redeemable Points")

    def earned_for(self, net_amount):
        """Points earned for spending `net_amount` (ex-tax)."""
        return round_float((net_amount or 0) * (self.points_per_unit or 0), rounding=0.01)

    def value_of(self, points):
        """Currency value of `points`."""
        return round_float((points or 0) * (self.currency_per_point or 0), rounding=0.01)

    def points_for_value(self, amount):
        """Points needed to cover `amount` of currency."""
        rate = self.currency_per_point or 0
        return round_float((amount or 0) / rate, rounding=0.01) if rate else 0.0


class LoyaltyCard(Model):
    _verbose_name = "Loyalty Card"
    _name_field = "code"
    _track = True

    code = Char(max_length=50, required=True, description="Card Number")
    program = ManyToOne(
        "LoyaltyProgram", related_name="cards", required=True, on_delete="RESTRICT", description="Program"
    )
    contact = ManyToOne(
        "Contact", related_name="loyalty_cards", required=True, on_delete="CASCADE", description="Customer"
    )
    company = ManyToOne(
        "Company",
        related_name="loyalty_cards",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    active = Boolean(default=True, description="Active")
    transactions = OneToMany("LoyaltyTransaction", related_name="card", description="Transactions")
    points = Float(calculate="compute_points", store=True, description="Points Balance")

    @Model.calculate("transactions", "transactions__points")
    async def compute_points(self):
        await self.fetch_related("transactions")
        self.points = round_float(sum(t.points or 0 for t in (self.transactions or [])), rounding=0.01)

    async def create(cls, records):
        for rec in records:
            if not rec.get("code"):
                rec["code"] = f"LOY-{uuid_lib.uuid4().hex[:10].upper()}"
        return await super().create(records)

    async def for_contact(cls, contact, program):
        """Find the contact's active card on `program`, creating one if absent."""
        contact_id = contact.id if hasattr(contact, "id") else contact
        program_id = program.id if hasattr(program, "id") else program
        card = await cls.filter(contact=contact_id, program=program_id, active=True).first()
        if card:
            return card
        await program.fetch_related("company")
        return await cls.create(
            contact=contact_id,
            program=program_id,
            company=program.company.id if program.company else None,
        )

    async def _balance(self):
        await self.fetch_related("transactions")
        return sum(t.points or 0 for t in (self.transactions or []))

    async def earn(self, points, reference=None):
        if (points or 0) <= 0:
            return None
        return await get_model("LoyaltyTransaction").create(
            card=self.id,
            type="Earn",
            points=round_float(points, rounding=0.01),
            description=reference,
        )

    async def redeem(self, points, reference=None):
        if (points or 0) <= 0:
            return None
        balance = await self._balance()
        if points > balance + 1e-9:
            raise UserError(f"Loyalty card {self.code} has {balance} points; cannot redeem {points}.")
        return await get_model("LoyaltyTransaction").create(
            card=self.id,
            type="Redeem",
            points=-round_float(points, rounding=0.01),
            description=reference,
        )


class LoyaltyTransaction(Model):
    _verbose_name = "Loyalty Transaction"

    card = ManyToOne("LoyaltyCard", related_name="transactions", required=True, on_delete="CASCADE", description="Card")
    type = Selection(
        choices=["Earn", "Redeem", "Adjustment", "Expiry"],
        default="Earn",
        max_length=15,
        description="Type",
    )
    points = Float(default=0.0, description="Points", hint="Signed: positive earns, negative redeems.")
    date = Datetime(default=lambda self: datetime.now(), description="Date")
    description = Char(max_length=255, description="Reference")
