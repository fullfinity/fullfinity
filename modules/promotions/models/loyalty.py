# SPDX-License-Identifier: Apache-2.0
"""Loyalty points — a cross-channel commerce primitive, modelled like
GiftCard/GiftCardTransaction: a card's balance is the signed sum of its transactions.

Earned on a confirmed sale in every channel — a POS sale, and a sales order whether keyed in
the back office or placed online (SaleOrder._settle_loyalty_points) — and spent at the POS
till, in the online cart, and on a quote through Redeem Loyalty Points
(SaleOrder.redeem_loyalty_points, which the cart uses too).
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
    currency_per_point = Monetary(
        default=0.01,
        description="Value per Point",
        currency_field="company__currency",
        hint="Redemption value of one point, in company currency.",
    )
    min_redeem_points = Float(default=0.0, description="Minimum Redeemable Points")

    def earned_for(self, net_amount):
        """Points earned for spending `net_amount` (ex-tax)."""
        return round_float((net_amount or 0) * (self.points_per_unit), rounding=0.01)

    def value_of(self, points):
        """Currency value of `points`."""
        return round_float((points or 0) * (self.currency_per_point), rounding=0.01)

    def points_for_value(self, amount):
        """Points needed to cover `amount` of currency."""
        rate = self.currency_per_point
        return round_float((amount or 0) / rate, rounding=0.01) if rate else 0.0

    async def resolve_for_company(cls, company_id):
        """The company's loyalty program — the ONE answer every channel asks for.

        Loyalty is a relationship between a customer and a BUSINESS, so which program a
        customer earns on must not depend on where they happened to shop. Each channel used
        to answer for itself: the register read its own `loyalty_program`, while the
        storefront took `LoyaltyCard.filter(contact=…, active=True).first()` — an
        unconstrained first-row pick. With one program those agreed by luck; with two, a
        customer could earn in store and see a different balance online, or none.

        Returns None when the company runs no programme, which every caller already handles
        (loyalty is simply not offered).
        """
        if not company_id:
            return None
        # `active=True` is the selector; `order_by` only makes the answer deterministic if a
        # second active row ever slips past the guard below.
        return await cls.filter(company=company_id, active=True).order_by("id ASC").first()

    async def _assert_single_active(cls, company_id, exclude_id=None):
        """One active program per company — the invariant `resolve_for_company` relies on.

        Without it "the company's program" has no meaning and resolution silently becomes
        a race with row order. A second program is still allowed as an ARCHIVED predecessor
        (history, and old cards keep resolving through their own `program` FK); it just
        cannot be active at the same time.
        """
        if not company_id:
            return
        # A company runs one, occasionally two rows here — fetch and filter in Python rather
        # than expressing the exclusion in the query.
        active = await cls.filter(company=company_id, active=True).all()
        clash = next((p for p in active if p.id != exclude_id), None)
        if clash:
            raise ValidationError(
                t(
                    "This company already runs the loyalty program '{program}'. Deactivate "
                    "it before starting another — a customer can only earn on one.",
                    program=clash.name,
                )
            )

    async def create(cls, records):
        # Validated AFTER creation, not on the incoming vals: `company` is usually left to
        # its default, so it is absent from `records` and the guard would read None and wave
        # everything through — which is exactly what it did until a test created a second
        # active programme without naming a company. The raise aborts the transaction, so
        # nothing is left behind.
        result = await super().create(records)
        for instance in result:
            if instance.active:
                await cls._assert_single_active(instance.company_id, exclude_id=instance.id)
        return result

    async def update(cls, records, **vals):
        # Only a change that RESULTS in an active program can clash — deactivating one, or
        # editing the points rate on the one that is already active, must not trip on itself
        # (hence excluding the record being written).
        if vals.get("active") is True or ("company" in vals and vals.get("active") is not False):
            for record in records:
                if vals.get("active", record.active):
                    await cls._assert_single_active(vals.get("company", record.company_id), exclude_id=record.id)
        return await super().update(records, **vals)


class LoyaltyCard(Model):
    _verbose_name = "Loyalty Card"
    _name_field = "code"
    _track = True

    # The card's identity, generated in `create` when blank. Never copied: a duplicated
    # card is a new card, and two cards answering to one number would split its points.
    code = Char(max_length=50, required=True, description="Card Number", clone=False)
    program = ManyToOne(
        "LoyaltyProgram", related_name="cards", required=True, on_delete="RESTRICT", description="Program"
    )
    # Held by the COMMERCIAL ENTITY (Contact.commercial_entity): a customer with no related
    # company holds their own; a person under a company earns on, and spends from, the
    # company's one card. Orders from three Acme employees used to build three separate
    # balances and none of them Acme's. Who actually earned or spent a movement is kept on
    # the transaction.
    contact = ManyToOne(
        "Contact", related_name="loyalty_cards", required=True, on_delete="CASCADE", description="Customer",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address') & Q(parent=None)",
        hint="A company's people all earn on, and spend from, the company's card.",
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
        for record in self:
            record.points = round_float(sum(t.points for t in (record.transactions or [])), rounding=0.01)

    async def create(cls, records):
        for rec in records:
            if not rec.get("code"):
                rec["code"] = f"LOY-{uuid_lib.uuid4().hex[:10].upper()}"
        result = await super().create(records)
        await cls._assert_held_by_commercial_entity(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "contact" in vals:
            await cls._assert_held_by_commercial_entity(records)
        return result

    async def _assert_held_by_commercial_entity(cls, cards):
        """A card belongs to the contact who trades — never to a person under a company,
        whose card would hold points the company's own card never sees."""
        Contact = get_model("Contact")
        tops = await Contact.commercial_entity_ids([card.contact_id for card in cards])
        for card in cards:
            top_id = tops.get(card.contact_id)
            if top_id and top_id != card.contact_id:
                company = await Contact.filter(id=top_id).include_archived().first()
                raise ValidationError(t(
                    "Loyalty points belong to the company a person works for. Give the card "
                    "to {company} instead — everyone there earns on it and can spend it.",
                    company=company.name,
                ))

    async def holder_id_for(cls, contact):
        """The contact whose card `contact` earns on and spends from — THE answer every
        channel asks (orders, the till, the storefront). `contact` is a record or an id."""
        # An id arrives from the till's client call (sometimes as a string); a record from
        # server code.
        contact_id = int(contact) if isinstance(contact, (int, str)) else contact.id
        return (await get_model("Contact").commercial_entity_ids([contact_id]))[contact_id]

    async def find_for_contact(cls, contact, program):
        """The active card `contact` earns on for `program`, or None — never creates one."""
        if not contact or not program:
            return None
        return await cls.filter(
            contact=await cls.holder_id_for(contact), program=program.id, active=True
        ).first()

    async def for_contact(cls, contact, program):
        """The active card `contact` earns on for `program`, creating it if absent."""
        card = await cls.find_for_contact(contact, program)
        if card:
            return card
        return await cls.create(
            contact=await cls.holder_id_for(contact),
            program=program.id,
            company=program.company_id,
        )

    async def _balance(self):
        await self.fetch_related("transactions")
        return sum(t.points for t in (self.transactions or []))

    async def earn(self, points, reference=None, order=None, contact=None):
        """Credit `points`. `contact` is who earned them — on a company's card, the person
        who placed the order; defaults to the card's holder."""
        if (points or 0) <= 0:
            return None
        return await get_model("LoyaltyTransaction").create(
            card=self.id,
            contact=contact or self.contact_id,
            type="Earn",
            points=round_float(points, rounding=0.01),
            description=reference,
            sale_order=order,
        )

    async def redeem(self, points, reference=None, order=None, contact=None):
        if (points or 0) <= 0:
            return None
        balance = await self._balance()
        if points > balance + 1e-9:
            raise UserError(t("Loyalty card {code} has {balance} points; cannot redeem {points}.", code=self.code, balance=balance, points=points))
        return await get_model("LoyaltyTransaction").create(
            card=self.id,
            contact=contact or self.contact_id,
            type="Redeem",
            points=-round_float(points, rounding=0.01),
            description=reference,
            sale_order=order,
        )


class LoyaltyTransaction(Model):
    _verbose_name = "Loyalty Transaction"
    _name_field = "description"

    card = ManyToOne("LoyaltyCard", related_name="transactions", required=True, on_delete="CASCADE", description="Card")
    # Who earned or spent this movement. On a person's own card that is the holder; on a
    # company's card it is the employee who placed the order, so the company can see which
    # of its people the points came from.
    contact = ManyToOne(
        "Contact",
        related_name="loyalty_transactions",
        on_delete="SET NULL",
        description="By",
    )
    type = Selection(
        choices=["Earn", "Redeem", "Adjustment", "Expiry"],
        default="Earn",
        max_length=15,
        description="Type",
    )
    points = Float(default=0.0, description="Points", hint="Signed: positive earns, negative redeems.")
    date = Datetime(default=lambda self: utc_now(), description="Date")
    description = Char(max_length=255, description="Reference")
    # The sales order (back office or online) this movement belongs to — what makes
    # earning on confirmation idempotent and lets a cancellation take its points back.
    # POS movements carry their sale's name in `description` instead.
    sale_order = ManyToOne(
        "SaleOrder",
        related_name="loyalty_transactions",
        on_delete="SET NULL",
        description="Sales Order",
    )
