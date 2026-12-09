# SPDX-License-Identifier: Apache-2.0
"""A course's attempt rules hold wherever its exam is opened from: the limit (which counted
nothing before), the period it is counted over, the wait after a failed attempt — and renewing a
certificate by passing the exam again, which used to be graded and then change nothing."""
from datetime import timedelta

from fullfinity.engine.base import ValidationError, get_model
from fullfinity.engine.utils import utc_now

from fullfinity.modules.elearning.tests.test_progression import ElearningTestBase


class AttemptBase(ElearningTestBase):
    async def _exam_course(self, **rules):
        Survey = get_model("Survey")
        exam = (await Survey.create([{
            "title": "Final Exam", "access_mode": "Logged-in users", "state": "Draft",
            "is_quiz": True, "scoring_mode": "Percentage", "passing_score": 100.0,
        }]))[0]
        self.q = (await get_model("SurveyQuestion").create([{
            "survey": exam.id, "question_type": "Single Choice", "title": "Pick", "is_scored": True,
            "points": 1.0, "required": True,
        }]))[0]
        self.right = (await get_model("SurveyChoice").create([{
            "question": self.q.id, "label": "Right", "is_correct": True, "points": 1.0}]))[0]
        self.wrong = (await get_model("SurveyChoice").create([{"question": self.q.id, "label": "Wrong"}]))[0]
        await exam.action_open()
        course = await self._course(passing_policy="Final exam only", final_exam=exam.id, **rules)
        section = await self._section(course)
        await self._lesson(section, title="Read me", is_required=True)
        return course, await Survey.filter(id=exam.id).first()

    async def _attempt(self, exam, contact, right=False):
        sitting = await exam.start_sitting(respondent=contact)
        choice = self.right if right else self.wrong
        return await exam.record_response({self.q.id: choice.id}, respondent=contact,
                                          response_token=sitting.response_token)


class TestAttemptRules(AttemptBase):
    async def test_the_limit_is_enforced_where_the_attempt_starts(self):
        course, exam = await self._exam_course(max_attempts=2)
        contact = await self._contact("Max Tries")
        await self._enroll(course, contact)
        self.assertTrue(await exam.needs_sitting())
        await self._attempt(exam, contact)
        await self._attempt(exam, contact)
        self.assertIn("2", await exam._sitting_refusal(contact))
        with self.assertRaises(Exception):
            await exam.start_sitting(respondent=contact)

    async def test_an_unfinished_attempt_counts(self):
        course, exam = await self._exam_course(max_attempts=1)
        contact = await self._contact("Peeker")
        await self._enroll(course, contact)
        sitting = await exam.start_sitting(respondent=contact)
        await sitting.update(state="Completed")  # walked away; graded later
        self.assertIsNotNone(await exam._sitting_refusal(contact))

    async def test_attempts_outside_the_period_do_not_count(self):
        course, exam = await self._exam_course(max_attempts=1, attempt_period_days=365)
        contact = await self._contact("Last Year")
        await self._enroll(course, contact)
        old = await self._attempt(exam, contact)
        await old.update(started_at=utc_now() - timedelta(days=400))
        self.assertIsNone(await exam._sitting_refusal(contact))

    async def test_a_failed_attempt_waits_before_the_next(self):
        course, exam = await self._exam_course(retake_wait_days=14)
        contact = await self._contact("Retaker")
        await self._enroll(course, contact)
        await self._attempt(exam, contact)
        self.assertIn("try again on", await exam._sitting_refusal(contact))

    async def test_someone_not_enrolled_cannot_start(self):
        course, exam = await self._exam_course(max_attempts=3)
        self.assertIn("Enroll", await exam._sitting_refusal(await self._contact("Outsider")))


class TestCourseExamTestRun(AttemptBase):
    """Whoever builds the course tries its exam without enrolling, and the try counts nowhere:
    not as an attempt, not as progress. It used to refuse them ("Enroll in … to take this")."""

    async def test_the_author_test_runs_the_exam_without_enrolling(self):
        course, exam = await self._exam_course(max_attempts=1)
        author = await self._contact("Course Author")
        self.assertIn("Enroll", await exam._sitting_refusal(author))
        sitting = await exam.start_sitting(respondent=author, test=True)
        response = await exam.record_response({self.q.id: self.right.id}, respondent=author,
                                              response_token=sitting.response_token, test=True)
        self.assertEqual((response.is_test, response.is_passed), (True, True))
        self.assertIsNone(response.enrollment_id)

    async def test_a_test_run_is_not_an_attempt(self):
        course, exam = await self._exam_course(max_attempts=1)
        learner = await self._contact("Enrolled Author")
        enrollment = await self._enroll(course, learner)
        sitting = await exam.start_sitting(respondent=learner, test=True)
        await exam.record_response({self.q.id: self.wrong.id}, respondent=learner,
                                   response_token=sitting.response_token, test=True)
        self.assertEqual(await enrollment.attempts_at(exam, course), [])
        self.assertIsNone(await exam._sitting_refusal(learner))


class TestRenewal(AttemptBase):
    async def test_passing_again_near_expiry_renews_the_certificate(self):
        course, exam = await self._exam_course(max_attempts=3)
        await course.update(is_certification=True, certificate_validity_months=24)
        course = await get_model("Course").filter(id=course.id).first()
        if not course.certificate_report_id:
            self.skipTest("no course certificate report is installed")
        contact = await self._contact("Renewer")
        enrollment = await self._enroll(course, contact)
        progress = (await get_model("LessonProgress").create([{
            "enrollment": enrollment.id,
            "lesson": (await get_model("Lesson").filter(course=course.id).first()).id}]))[0]
        await progress.mark_complete()
        old_expiry = utc_now() + timedelta(days=20)
        await enrollment.update(state="Certified", certified_on=utc_now() - timedelta(days=700),
                                certificate_expires_on=old_expiry)

        await self._attempt(exam, contact, right=True)
        enrollment = await get_model("Enrollment").filter(id=enrollment.id).first()
        self.assertEqual(enrollment.state, "Certified")
        self.assertGreater(enrollment.certificate_expires_on, old_expiry + timedelta(days=600))

    async def test_a_certificate_far_from_expiry_is_not_retaken(self):
        course, exam = await self._exam_course(max_attempts=3)
        contact = await self._contact("Holder")
        enrollment = await self._enroll(course, contact)
        await enrollment.update(state="Certified", certified_on=utc_now(),
                                certificate_expires_on=utc_now() + timedelta(days=700))
        self.assertIn("certified until", await exam._sitting_refusal(contact))

    async def test_the_holder_is_reminded_once_before_expiry(self):
        course = await self._course(is_certification=True)
        contact = (await get_model("Contact").create([{
            "name": "Reminded", "email": "reminded@example.test"}]))[0]
        enrollment = await self._enroll(course, contact)
        await enrollment.update(state="Certified", certified_on=utc_now() - timedelta(days=700),
                                certificate_expires_on=utc_now() + timedelta(days=30))
        Enrollment = get_model("Enrollment")
        self.assertGreaterEqual(await Enrollment.cron_remind_renewals(), 1)
        enrollment = await Enrollment.filter(id=enrollment.id).first()
        self.assertIsNotNone(enrollment.renewal_reminded_on)
        await Enrollment.cron_remind_renewals()
        sent = await get_model("Message").filter(
            model="Enrollment", document=enrollment.id, direction="Outbound").count()
        self.assertEqual(sent, 1)


class TestReservedSlugs(AttemptBase):
    async def test_a_lesson_cannot_take_the_exam_pages_address(self):
        course = await self._course()
        section = await self._section(course)
        with self.assertRaises(ValidationError):
            await self._lesson(section, title="Final Exam", slug="final-exam")


class TestExamRoutes(AttemptBase):
    async def test_opening_the_exam_page_spends_nothing_and_start_does(self):
        from fullfinity.modules.elearning.tests.test_learner_route_security import _FakeRequest, _controller

        course, exam = await self._exam_course(max_attempts=2)
        await course.update(state="Published")
        contact = await self._contact("Starter")
        enrollment = await self._enroll(course, contact)
        ctrl = _controller(contact)

        config, start = await ctrl._attempt_panel(exam, course, contact, enrollment, exam.public_token)
        self.assertIsNone(config)
        self.assertEqual((start["refusal"], start["attempts_used"]), (None, 0))

        request = _FakeRequest(form={"survey": str(exam.id)})
        request.headers, request.client = {}, None
        response = await ctrl.course_start_attempt(request, course.slug)
        self.assertEqual(response.headers["location"], f"/courses/{course.slug}/final-exam")
        config, start = await ctrl._attempt_panel(exam, course, contact, enrollment, exam.public_token)
        self.assertIsNone(start)
        self.assertTrue(config["resume_token"])

    async def test_start_refuses_a_survey_that_is_not_this_courses(self):
        from fastapi import HTTPException
        from fullfinity.modules.elearning.tests.test_learner_route_security import _FakeRequest, _controller

        course, _exam = await self._exam_course(max_attempts=2)
        await course.update(state="Published")
        _other, other_exam = await self._exam_course(max_attempts=2)
        contact = await self._contact("Wrong Door")
        ctrl = _controller(contact)
        with self.assertRaises(HTTPException):
            await ctrl.course_start_attempt(_FakeRequest(form={"survey": str(other_exam.id)}), course.slug)


class TestQuizCourseRenewal(ElearningTestBase):
    """A certificate earned on quizzes alone is renewed by passing them again. It used to be
    impossible: the quizzes were already complete, so a new pass changed nothing, and an expired
    certificate of a course with no final exam stayed expired for ever."""

    async def test_passing_the_quizzes_again_renews_an_expired_certificate(self):
        Survey = get_model("Survey")
        quiz = (await Survey.create([{
            "title": "Quiz", "access_mode": "Logged-in users", "state": "Draft",
            "is_quiz": True, "scoring_mode": "Percentage", "passing_score": 100.0,
        }]))[0]
        q = (await get_model("SurveyQuestion").create([{
            "survey": quiz.id, "question_type": "Single Choice", "title": "Pick", "is_scored": True,
            "points": 1.0, "required": True}]))[0]
        right = (await get_model("SurveyChoice").create([{
            "question": q.id, "label": "Right", "is_correct": True, "points": 1.0}]))[0]
        await quiz.action_open()
        course = await self._course(is_certification=True, passing_policy="All quizzes passed",
                                    certificate_validity_months=12)
        if not course.certificate_report_id:
            self.skipTest("no course certificate report is installed")
        section = await self._section(course)
        await self._lesson(section, title="Quiz", content_type="Quiz", quiz=quiz.id)
        contact = await self._contact("Lapsed Learner")
        enrollment = await self._enroll(course, contact)

        await quiz.record_response({q.id: right.id}, respondent=contact)
        enrollment = await get_model("Enrollment").filter(id=enrollment.id).first()
        self.assertEqual(enrollment.state, "Certified")

        await enrollment.update(state="Expired", certified_on=utc_now() - timedelta(days=400),
                                certificate_expires_on=utc_now() - timedelta(days=35))
        await quiz.record_response({q.id: right.id}, respondent=contact)
        enrollment = await get_model("Enrollment").filter(id=enrollment.id).first()
        self.assertEqual(enrollment.state, "Certified")
        self.assertGreater(enrollment.certificate_expires_on, utc_now() + timedelta(days=300))
