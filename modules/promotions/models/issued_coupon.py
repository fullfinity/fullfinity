# SPDX-License-Identifier: Apache-2.0
"""A coupon handed to one customer — issued by the system, never authored by hand.

A campaign code like SUMMER20 is a property of the promotion itself: one code, everyone
types it. An issued coupon is a different thing — one code belonging to one person,
earned by placing an order, good once. That is why it is its own record rather than a
copy of the promotion: a copy would duplicate the whole discount definition, product
scopes and junction rows included, for every coupon ever handed out.
"""

from fullfinity.engine.base import *
import secrets
import string


class IssuedCoupon(Model):
    _verbose_name = "Issued Coupon"
    _name_field = "code"
    _order_by = ["issued_on DESC"]

    code = Char(
        max_length=50,
        description="Code",
        required=True,
        unique=True,
    )
    promotion = ManyToOne(
        "Promotion",
        related_name="coupons_granting",
        required=True,
        on_delete="RESTRICT",
        description="Gives",
        hint="The discount this coupon grants when redeemed",
    )
    issued_from = ManyToOne(
        "Promotion",
        related_name="issued_coupons",
        on_delete="SET NULL",
        description="Earned From",
        hint="The rule that handed this coupon out",
    )
    contact = ManyToOne(
        "Contact",
        related_name="issued_coupons",
        on_delete="CASCADE",
        description="Held By",
    )
    source_order = ManyToOne(
        "SaleOrder",
        related_name="issued_coupons",
        on_delete="SET NULL",
        description="Earned On",
    )

    issued_on = Datetime(
        description="Issued",
        default=lambda self: utc_now(),
        required=True,
    )
    valid_until = Date(
        description="Valid Until",
        hint="After this date the code stops working",
    )

    # Redemption. `used_on` is the single fact — a separate "used" flag or a state
    # column would be a second source of truth for the same thing, and the two
    # eventually disagree.
    used_on = Datetime(description="Used On")
    used_order = ManyToOne(
        "SaleOrder",
        related_name="redeemed_coupons",
        on_delete="SET NULL",
        description="Used On Order",
    )

    # Withdrawn rather than deleted: it was issued, the customer may have been told, and
    # the reason is part of the record.
    revoked_on = Datetime(description="Revoked On")
    revoked_reason = Char(max_length=255, description="Revoked Reason")

    status = Selection(
        choices=["Unused", "Used", "Expired", "Revoked"],
        calculate="compute_status",
        store=False,
        description="Status",
    )

    company = ManyToOne(
        "Company",
        related_name="issued_coupons",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )

    @Model.calculate("used_on", "valid_until", "revoked_on", "company")
    async def compute_status(self):
        for record in self:
            today = await company_today(record.company_id)
            if record.revoked_on:
                record.status = "Revoked"
            elif record.used_on:
                record.status = "Used"
            elif record.valid_until and today > record.valid_until:
                record.status = "Expired"
            else:
                record.status = "Unused"

    async def generate_code(cls, prefix: str = "") -> str:
        """A fresh, unguessable code.

        The alphabet drops 0/O and 1/I: these are read aloud and typed off an email,
        where those pairs are the ones people get wrong.
        """
        chars = string.ascii_uppercase + string.digits
        chars = chars.replace("0", "").replace("O", "").replace("I", "").replace("1", "")
        while True:
            body = "".join(secrets.choice(chars) for _ in range(4))
            tail = "".join(secrets.choice(chars) for _ in range(4))
            code = f"{prefix}{body}-{tail}" if prefix else f"{body}-{tail}"
            if not await cls.filter(code=code).first():
                # A campaign code lives on the promotion, so a generated code must not
                # collide with one of those either — both are typed into the same box.
                Promotion = get_model("Promotion")
                if not await Promotion.filter(code=code).first():
                    return code

    async def is_valid(self, contact=None) -> tuple[bool, str]:
        """Can this coupon be redeemed right now, by this customer?"""
        if self.revoked_on:
            return False, self.revoked_reason or t("This coupon is no longer valid.")
        if self.used_on:
            return False, t("This coupon has already been used.")
        if self.valid_until and await company_today(self.company_id) > self.valid_until:
            return False, t("This coupon has expired.")
        if self.contact and contact:
            await self.fetch_related("contact")
            if self.contact.id != contact.id:
                return False, t("This coupon belongs to another customer.")
        return True, ""

    async def mark_used(cls, records, order=None):
        """Spend the coupon. Idempotent — a coupon already used is left alone."""
        for record in records:
            if record.used_on:
                continue
            await record.update(used_on=utc_now(), used_order=order)
