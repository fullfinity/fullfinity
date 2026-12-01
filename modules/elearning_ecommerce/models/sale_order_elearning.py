# SPDX-License-Identifier: Apache-2.0
"""Enrol the buyer when an order for a course-linked product is confirmed.

Hooks the sales ``_on_order_confirmed`` seam (the same one promotions/inventory
use) so no confirmation code is patched. Enrolment is idempotent — re-confirming
or buying twice never creates duplicate enrolments.
"""

from fullfinity.engine.base import *


class SaleOrderElearning(Model):
    __inherit__ = "SaleOrder"

    async def _on_order_confirmed(self):
        await super()._on_order_confirmed()
        # Elevated: granting the courses an order paid for is the order's own business: whoever confirms it
        # — a salesperson with no eLearning role, or the shopper at checkout — need not be able
        # to read enrolments for it to happen.
        with elevate():
            await self._grant_course_access()

    async def _grant_course_access(self):
        await self.fetch_related("lines", "contact")
        if not self.contact:
            return
        Enrollment = get_model("Enrollment")
        await self.contact.fetch_related("parent")
        partner_org_id = self.contact.parent.id if self.contact.parent else None

        for line in (self.lines or []):
            await line.fetch_related("product_variant", "product_variant__product")
            product = line.product_variant.product if line.product_variant else None
            if not product or not product.course_id:
                continue
            existing = await Enrollment.filter(
                course=product.course_id, student=self.contact.id,
            ).first()
            if existing:
                continue
            await Enrollment.create([{
                "course": product.course_id,
                "student": self.contact.id,
                "partner_org": partner_org_id,
                "source": "Purchased",
            }])
