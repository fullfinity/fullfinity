# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import date, timedelta


class IssueCouponWizard(Model):
    """Hand a promotion's coupon to one customer, without waiting for them to earn it.

    Two uses, one mechanism. The support case: someone rings up unhappy and you want to
    give them 10% off, so one coupon tied to that person. The mailing case: 5,000 codes
    with no holder, each distinct and single-use, handed out however you like. Both mint
    exactly what the automatic path mints, so there is one kind of issued coupon rather
    than a hand-made variant that behaves subtly differently.
    """

    _verbose_name = "Issue Coupon"
    _transient = True

    promotion = ManyToOne(
        "Promotion",
        related_name="issue_wizards",
        required=True,
        description="Promotion",
        on_delete="CASCADE",
        hint="The discount the issued coupon grants",
    )
    # Blank when generating a batch — a mailing's codes belong to whoever ends up
    # holding them, which is not knowable when they are printed.
    contact = ManyToOne(
        "Contact",
        related_name="coupon_issue_wizards",
        description="Customer",
        on_delete="CASCADE",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
        hint="Leave empty to generate unassigned codes for a mailing or print run",
    )
    quantity = Integer(
        default=1,
        description="How Many",
        hint="Generate a batch of codes — each one distinct and single-use",
    )
    valid_until = Date(
        description="Valid Until",
        default=lambda self: None,
        hint="Leave empty to use the promotion's own validity period",
    )

    async def action_confirm(self):
        await self.fetch_related("promotion", "contact")
        if not self.promotion:
            raise UserError(t("No promotion to issue a coupon for."))

        count = max(1, int(self.quantity or 1))
        if count > 1 and self.contact:
            raise UserError(
                t("A batch is generated unassigned — leave the customer empty, or issue one coupon.")
            )

        coupons = []
        for _ in range(count):
            coupons.append(
                await self.promotion.issue_coupon(
                    contact=self.contact, valid_until=self.valid_until
                )
            )

        if count == 1 and self.contact:
            return {
                "type": "notify",
                "color": "green",
                "message": t("Coupon {code} issued to {customer}.",
                             code=coupons[0].code, customer=self.contact.name),
            }
        if count == 1:
            return {
                "type": "notify",
                "color": "green",
                "message": t("Unassigned coupon {code} generated.", code=coupons[0].code),
            }
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Generated {count} unassigned coupon code.",
                "Generated {count} unassigned coupon codes.",
                count=len(coupons),
            ),
        }
