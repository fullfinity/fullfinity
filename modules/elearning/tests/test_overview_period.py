# SPDX-License-Identifier: Apache-2.0
"""The Learning Overview counts the certificates earned in the chosen period and compares them
with the period before."""
from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class CourseOverviewPeriodTest(TestCase):
    async def _overview(self):
        return await get_model("CourseOverview").new({}, True, ctx={"default_period": "Last 30 Days"})

    async def test_certified_is_for_the_period(self):
        course = (await get_model("Course").create([{
            "title": "Period Course", "slug": "period-course-overview", "access_mode": "Enrolled only",
        }]))[0]
        Contact = get_model("Contact")
        lately = (await Contact.create(name="Certified Lately"))[0]
        earlier = (await Contact.create(name="Certified Earlier"))[0]
        before = await self._overview()

        Enrollment = get_model("Enrollment")
        await Enrollment.create([
            {"course": course.id, "student": lately.id, "certified_on": utc_now()},
            {"course": course.id, "student": earlier.id, "certified_on": utc_now() - timedelta(days=40)},
        ])

        after = await self._overview()
        self.assertEqual(after.certified, before.certified + 1)
        self.assertEqual(after.certified_before, before.certified_before + 1)

    async def test_changing_the_period_recomputes_the_figures(self):
        overview = await self._overview()
        overview.period = "Last 12 Months"
        await overview.on_period_change()
        self.assertIsNotNone(overview.certified_before)
