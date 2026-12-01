# SPDX-License-Identifier: Apache-2.0
"""A course's rolled-up statistics, and whether they STAY right.

`Course` carries three counts over one relation (`enrollments`) plus one over `lessons`.
They used to be computed by fetching every enrolment and counting the resulting objects
in Python; they are now `aggregate=Count(...)`, resolved in one grouped query with a
FILTER clause each.

The interesting half is not the first value — it is invalidation. A stored statistic that
is correct when written and never refreshed looks exactly like a correct one: no error, no
empty cell, just a number that quietly stopped being true. Two dependencies matter and
only one is obvious:

* the RELATION — a new or deleted enrolment moves every count;
* the FILTER'S FIELDS — flipping an enrolment to Certified moves `certified_count`
  without touching the relation or any counted column at all.

The second is the one a hand-written compute usually forgets to declare, so it is tested
directly rather than inferred from the first.

Run: ./fullfinity-server -c config.yaml test --module elearning -k AggregateStats
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class AggregateStatsTest(TestCase):
    async def _course(self, title="Aggregation 101"):
        Course = get_model("Course")
        return await Course.create(title=title)

    async def _student(self, name):
        Contact = get_model("Contact")
        return await Contact.create(name=name)

    async def _enroll(self, course, name, state="Enrolled"):
        Enrollment = get_model("Enrollment")
        student = await self._student(name)
        return await Enrollment.create(
            course=course.id, student=student.id, state=state
        )

    async def _reload(self, course):
        Course = get_model("Course")
        return await Course.filter(id=course.id).first()

    async def test_counts_start_at_zero_on_a_fresh_course(self):
        course = await self._reload(await self._course())
        self.assertEqual(course.enrollment_count, 0)
        self.assertEqual(course.certified_count, 0)
        self.assertEqual(course.lesson_count, 0)

    async def test_a_new_enrollment_updates_the_stored_count(self):
        course = await self._course("Growing")
        await self._enroll(course, "first")

        self.assertEqual((await self._reload(course)).enrollment_count, 1)

        await self._enroll(course, "second")
        self.assertEqual((await self._reload(course)).enrollment_count, 2)

    async def test_the_filtered_count_tracks_a_state_CHANGE(self):
        """The dependency nothing else covers.

        Nothing is created or deleted here — one existing child's field flips. If the
        filter's fields were not declared as dependencies, the relation never changed,
        no cascade fires, and `certified_count` keeps its old value forever.
        """
        course = await self._course("Certifying")
        enrollment = await self._enroll(course, "learner", state="Enrolled")

        self.assertEqual((await self._reload(course)).certified_count, 0)

        await enrollment.update(state="Certified")

        self.assertEqual(
            (await self._reload(course)).certified_count,
            1,
            "certified_count did not follow the enrolment's state — the filter's fields "
            "are not registered as dependencies, so nothing marks the count stale",
        )

    async def test_the_three_enrollment_stats_disagree_correctly(self):
        """Three FILTERs in one query must each answer their own predicate.

        Sharing a query is what makes these cheap; it is also where a misbound filter
        hides, because every count comes back plausible. The states here are chosen so
        that all three answers differ.
        """
        course = await self._course("Mixed")
        await self._enroll(course, "a", state="Enrolled")
        await self._enroll(course, "b", state="Completed")
        await self._enroll(course, "c", state="Certified")
        await self._enroll(course, "d", state="Expired")

        fetched = await self._reload(course)
        self.assertEqual(fetched.enrollment_count, 4)
        self.assertEqual(fetched.completed_count, 3)  # Completed + Certified + Expired
        self.assertEqual(fetched.certified_count, 1)

    async def test_completion_rate_is_arithmetic_over_the_stored_counts(self):
        """The rate is no longer a second pass over materialised children — it reads two
        integers this model already stores. It must still be right, and it must follow
        the counts it derives from."""
        course = await self._course("Rated")
        await self._enroll(course, "x", state="Completed")
        await self._enroll(course, "y", state="Enrolled")

        fetched = await self._reload(course)
        self.assertEqual(fetched.enrollment_count, 2)
        self.assertEqual(fetched.completed_count, 1)
        self.assertAlmostEqual(fetched.completion_rate, 50.0, places=4)

    async def test_an_empty_course_has_a_zero_rate_not_a_division_error(self):
        course = await self._reload(await self._course("Empty"))
        self.assertEqual(course.completion_rate, 0.0)

    async def test_counts_are_per_course_across_a_page(self):
        one = await self._course("One")
        two = await self._course("Two")
        await self._enroll(one, "solo")
        await self._enroll(two, "duo-1")
        await self._enroll(two, "duo-2")

        Course = get_model("Course")
        rows = await Course.filter(id__in=[one.id, two.id]).all()
        counts = {row.id: row.enrollment_count for row in rows}

        self.assertEqual(counts[one.id], 1)
        self.assertEqual(counts[two.id], 2)
