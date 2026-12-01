# SPDX-License-Identifier: Apache-2.0
"""A course that is sold is not free to self-enroll in.

Linking a Product to a course makes buying it the way in (``SaleOrderElearning``), so the
self-enrollment rule refuses it — otherwise the catalog's "Enroll Now" (or a crafted POST
to the enroll route) hands out the paid course for nothing.
"""

from fullfinity.engine.base import *


class CourseElearningEcommerce(Model):
    __inherit__ = "Course"

    async def self_enrollment_refusal(self):
        refusal = await super().self_enrollment_refusal()
        if refusal:
            return refusal
        products = await get_model("Product").filter(course=self.id).order_by("id ASC").all()
        if not products:
            return None
        listed = next((p for p in products if p.website_published), None)
        return {
            "message": t("Enrollment comes with buying this course."),
            "url": f"/shop/product/{listed.website_slug or listed.id}" if listed else None,
            "url_label": t("Buy This Course"),
        }
