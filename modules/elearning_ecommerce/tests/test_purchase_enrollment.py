# SPDX-License-Identifier: Apache-2.0
"""Confirming an order for a course-linked product enrolls the buyer."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestPurchaseEnrollment(TestCase):
    async def _setup(self):
        Course = get_model("Course")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        course = (await Course.create([{"title": "Sellable Course", "state": "Published"}]))[0]
        customer = await Contact.create(name="Buyer Co", is_customer=True)
        product = await Product.create(name="Course Access", track_inventory=False, sale_price=99.0)
        await product.update(course=course.id)
        variant = await ProductVariant.filter(product=product.id).first()
        return course, customer, variant

    async def test_confirm_enrolls_buyer(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Enrollment = get_model("Enrollment")
        course, customer, variant = await self._setup()

        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Course Access",
            product_variant=variant, quantity=1, unit_price=99.0,
        )
        await order.action_confirm()

        enrollments = await Enrollment.filter(course=course.id, student=customer.id).all()
        self.assertEqual(len(enrollments), 1)
        self.assertEqual(enrollments[0].source, "Purchased")

    async def test_enrollment_is_idempotent(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Enrollment = get_model("Enrollment")
        course, customer, variant = await self._setup()

        # Buy the same course twice.
        for _ in range(2):
            order = await SaleOrder.create(contact=customer)
            await SaleOrderLine.create(
                order=order, display_type="Product", description="Course Access",
                product_variant=variant, quantity=1, unit_price=99.0,
            )
            await order.action_confirm()

        enrollments = await Enrollment.filter(course=course.id, student=customer.id).all()
        self.assertEqual(len(enrollments), 1)

    async def test_non_course_product_does_not_enroll(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Enrollment = get_model("Enrollment")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        customer = await Contact.create(name="Plain Buyer", is_customer=True)
        product = await Product.create(name="Just a Widget", track_inventory=False, sale_price=10.0)
        variant = await ProductVariant.filter(product=product.id).first()

        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Widget",
            product_variant=variant, quantity=1, unit_price=10.0,
        )
        await order.action_confirm()

        self.assertEqual(await Enrollment.filter(student=customer.id).count(), 0)

    async def test_a_salesperson_without_elearning_access_can_confirm_a_course_order(self):
        """The course an order paid for is granted as part of confirming it, not as the
        salesperson — who may hold no eLearning role at all."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Enrollment = get_model("Enrollment")
        course, customer, variant = await self._setup()
        salesperson = await self.role_user("sales_user_group")
        order = await SaleOrder.create(contact=customer, user=salesperson.id)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Course Access",
            product_variant=variant, quantity=1, unit_price=99.0,
        )

        async with self.act_as_role("sales_user_group"):
            await (await SaleOrder.filter(id=order.id).first()).action_confirm()

        self.assertEqual(await Enrollment.filter(course=course.id, student=customer.id).count(), 1)


class TestSoldCourseSelfEnrollment(TestCase):
    """A course sold as a product is not free to self-enroll in — buying it is the way in."""

    async def test_a_sold_course_refuses_self_enrollment(self):
        from fastapi import HTTPException
        from fullfinity.modules.elearning.routes.course import CourseControllerWebsite

        course = (await get_model("Course").create([{
            "title": "Paid Masterclass", "slug": "paid-masterclass-selfenroll",
            "state": "Published", "access_mode": "Enrolled only", "allow_self_enroll": True,
        }]))[0]
        product = await get_model("Product").create(name="Masterclass Access", track_inventory=False, sale_price=199.0)
        await product.update(course=course.id)
        learner = await get_model("Contact").create(name="Freeloader")

        ctrl = CourseControllerWebsite()
        ctrl._preview_mode = False

        async def current_contact():
            return learner

        async def no_db_selection(*args, **kwargs):
            return None

        ctrl._elearning_current_contact = current_contact
        ctrl._handle_database_selection = no_db_selection
        with self.assertRaises(HTTPException) as caught:
            await ctrl.course_enroll(None, course.slug)
        self.assertEqual(caught.exception.status_code, 403)
        count = await get_model("Enrollment").filter(course=course.id, student=learner.id).count()
        self.assertEqual(count, 0)
        self.assertIsNotNone(await course.self_enrollment_refusal())

    async def test_an_unsold_course_still_self_enrolls(self):
        course = (await get_model("Course").create([{
            "title": "Free Primer", "slug": "free-primer-selfenroll",
            "state": "Published", "access_mode": "Enrolled only", "allow_self_enroll": True,
        }]))[0]
        self.assertIsNone(await course.self_enrollment_refusal())
