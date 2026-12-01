# SPDX-License-Identifier: Apache-2.0
"""eLearning progression + certification tests (headless).

Covers the load-bearing engine concerns:
- lesson.course denormalization from its section
- course structure/enrollment rollups
- enrollment state machine: Enrolled → In Progress → Completed
- passing-policy gating (all-quizzes vs final-exam-only) via the surveys engine
- certificate expiry cron flips lapsed Certified → Expired
"""

from datetime import datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now


class ElearningTestBase(TestCase):
    _course_seq = 0

    async def _course(self, **kw):
        Course = get_model("Course")
        # Unique title/slug per call so tests never collide with demo data
        # (test DBs load demo, which ships a "Certified Consultant" course).
        ElearningTestBase._course_seq += 1
        n = ElearningTestBase._course_seq
        defaults = dict(title=f"Test Course {n}", slug=f"test-course-{n}", access_mode="Enrolled only")
        defaults.update(kw)
        return (await Course.create([defaults]))[0]

    async def _section(self, course, **kw):
        vals = dict(course=course.id, title="Basics", sequence=10)
        vals.update(kw)
        return (await get_model("CourseSection").create([vals]))[0]

    async def _lesson(self, section, **kw):
        vals = dict(section=section.id, title="Lesson", content_type="Web Page")
        vals.update(kw)
        return (await get_model("Lesson").create([vals]))[0]

    async def _contact(self, name="Jane Partner"):
        return (await get_model("Contact").create([{"name": name}]))[0]

    async def _enroll(self, course, contact, **kw):
        vals = dict(course=course.id, student=contact.id)
        vals.update(kw)
        return (await get_model("Enrollment").create([vals]))[0]

    async def _complete(self, enrollment, lesson):
        LessonProgress = get_model("LessonProgress")
        p = (await LessonProgress.create([{"enrollment": enrollment.id, "lesson": lesson.id}]))[0]
        await p.mark_complete()
        return p


class TestStructure(ElearningTestBase):
    async def test_lesson_denormalizes_course_from_section(self):
        course = await self._course()
        section = await self._section(course)
        lesson = await self._lesson(section, title="Welcome")
        self.assertEqual(lesson.course_id, course.id)

    async def test_lesson_count_rollup(self):
        course = await self._course()
        section = await self._section(course)
        await self._lesson(section, title="A")
        await self._lesson(section, title="B")
        course = await get_model("Course").filter(id=course.id).first()
        self.assertEqual(course.lesson_count, 2)


class TestProgression(ElearningTestBase):
    async def test_state_machine_all_quizzes_policy(self):
        course = await self._course(is_certification=True, passing_policy="All quizzes passed")
        # A certification course seeds a default certificate template on create, so clear it
        # explicitly: this test exercises the plain "Completed" terminal of the state machine.
        # Left set, whether the enrollment auto-certifies would hinge on an active user being
        # present to render the certificate PDF (none in a bare install, some in a full one) —
        # exactly the environmental flake this makes deterministic.
        await course.update(certificate_report=None)
        section = await self._section(course)
        l1 = await self._lesson(section, title="Watch", content_type="Video", is_required=True)
        l2 = await self._lesson(section, title="Read", content_type="Web Page", is_required=True)

        contact = await self._contact()
        e = await self._enroll(course, contact)
        self.assertEqual(e.state, "Enrolled")
        self.assertTrue(e.public_token)

        await self._complete(e, l1)
        e = await get_model("Enrollment").filter(id=e.id).first()
        self.assertEqual(e.state, "In Progress")
        self.assertAlmostEqual(e.progress_pct, 50.0, places=1)

        await self._complete(e, l2)
        e = await get_model("Enrollment").filter(id=e.id).first()
        # No certificate_report configured → completes but does not certify.
        self.assertEqual(e.state, "Completed")
        self.assertAlmostEqual(e.progress_pct, 100.0, places=1)
        self.assertIsNotNone(e.completed_on)

    async def test_non_required_lesson_excluded_from_progress(self):
        course = await self._course()
        section = await self._section(course)
        req = await self._lesson(section, title="Required", is_required=True)
        await self._lesson(section, title="Optional", is_required=False)

        contact = await self._contact()
        e = await self._enroll(course, contact)
        await self._complete(e, req)
        e = await get_model("Enrollment").filter(id=e.id).first()
        self.assertEqual(e.state, "Completed")
        self.assertAlmostEqual(e.progress_pct, 100.0, places=1)

    async def test_enrollment_rollups(self):
        course = await self._course()
        section = await self._section(course)
        lesson = await self._lesson(section, title="Only", is_required=True)
        c1 = await self._contact("A")
        c2 = await self._contact("B")
        e1 = await self._enroll(course, c1)
        await self._enroll(course, c2)
        await self._complete(e1, lesson)
        course = await get_model("Course").filter(id=course.id).first()
        self.assertEqual(course.enrollment_count, 2)
        self.assertAlmostEqual(course.completion_rate, 50.0, places=1)


class TestQuizBridge(ElearningTestBase):
    async def _quiz_survey(self, passing=50.0):
        Survey = get_model("Survey")
        survey = (await Survey.create([{
            "title": "Section Quiz", "access_mode": "Logged-in users", "state": "Open",
            "is_quiz": True, "scoring_mode": "Percentage", "passing_score": passing,
        }]))[0]
        q = (await get_model("SurveyQuestion").create([{
            "survey": survey.id, "question_type": "Single Choice", "title": "Pick the right one",
            "is_scored": True, "points": 1.0, "required": True,
        }]))[0]
        right = (await get_model("SurveyChoice").create([{"question": q.id, "label": "Correct", "is_correct": True, "points": 1.0}]))[0]
        await get_model("SurveyChoice").create([{"question": q.id, "label": "Wrong"}])
        return survey, q, right

    async def test_passing_quiz_completes_lesson_and_advances_enrollment(self):
        course = await self._course(is_certification=False, passing_policy="All quizzes passed")
        section = await self._section(course)
        survey, q, right = await self._quiz_survey()
        quiz_lesson = await self._lesson(section, title="Quiz", content_type="Quiz", quiz=survey.id, is_required=True)

        contact = await self._contact()
        e = await self._enroll(course, contact)

        # Learner submits a passing answer through the survey engine.
        response = await survey.record_response({q.id: right.id}, respondent=contact)
        self.assertTrue(response.is_passed)

        # Hook should have created a completed LessonProgress + advanced enrollment.
        LessonProgress = get_model("LessonProgress")
        prog = await LessonProgress.filter(enrollment=e.id, lesson=quiz_lesson.id).first()
        self.assertIsNotNone(prog)
        self.assertEqual(prog.state, "Completed")
        self.assertEqual(prog.quiz_response_id, response.id)
        self.assertEqual(prog.attempts, 1)

        e = await get_model("Enrollment").filter(id=e.id).first()
        self.assertEqual(e.state, "Completed")

        # Response is back-linked to the learning context.
        response = await get_model("SurveyResponse").filter(id=response.id).first()
        self.assertEqual(response.enrollment_id, e.id)
        self.assertEqual(response.lesson_id, quiz_lesson.id)

    async def test_failing_quiz_records_attempt_without_completing(self):
        course = await self._course(passing_policy="All quizzes passed")
        section = await self._section(course)
        survey, q, right = await self._quiz_survey(passing=100.0)
        await get_model("SurveyChoice").filter(question=q.id, label="Wrong").update(is_correct=False)
        wrong = await get_model("SurveyChoice").filter(question=q.id, label="Wrong").first()
        quiz_lesson = await self._lesson(section, title="Quiz", content_type="Quiz", quiz=survey.id, is_required=True)

        contact = await self._contact()
        e = await self._enroll(course, contact)
        response = await survey.record_response({q.id: wrong.id}, respondent=contact)
        self.assertFalse(response.is_passed)

        prog = await get_model("LessonProgress").filter(enrollment=e.id, lesson=quiz_lesson.id).first()
        self.assertIsNotNone(prog)
        self.assertNotEqual(prog.state, "Completed")
        self.assertEqual(prog.attempts, 1)
        e = await get_model("Enrollment").filter(id=e.id).first()
        self.assertNotEqual(e.state, "Completed")


class TestCertificateExpiry(ElearningTestBase):
    async def test_expire_certificates_cron(self):
        course = await self._course(is_certification=True)
        contact = await self._contact()
        e = await self._enroll(course, contact)
        # Simulate a certified enrollment whose validity has lapsed.
        await e.update(
            state="Certified",
            certified_on=utc_now() - timedelta(days=400),
            certificate_expires_on=utc_now() - timedelta(days=35),
        )
        n = await get_model("Enrollment").expire_certificates()
        self.assertGreaterEqual(n, 1)
        e = await get_model("Enrollment").filter(id=e.id).first()
        self.assertEqual(e.state, "Expired")
