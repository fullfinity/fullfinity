# SPDX-License-Identifier: Apache-2.0
"""What a learner's browser may and may not do through the public course routes.

Each case was reachable by a crafted request while the page simply didn't offer it:
- a QUIZ lesson completed by "mark complete" / a 100% watch-progress post, which satisfied
  the "All quizzes passed" policy and issued the certificate without the quiz being taken;
- self-enrollment in an Invite-only course;
- a comment posted under another person's name, or by a guest / a non-enrolled learner on
  a course whose discussion is for its learners.

Run: ./fullfinity-server -c config.yaml test --module elearning -k test_learner_route_security
"""

from fastapi import HTTPException

from fullfinity.engine.base import get_model
from fullfinity.modules.elearning.routes.course import CourseControllerWebsite
from fullfinity.modules.elearning.tests.test_progression import ElearningTestBase


class _FakeRequest:
    def __init__(self, body=None, form=None):
        self._body = body or {}
        self._form = form or {}
        self.query_params = {}

    async def json(self):
        return self._body

    async def form(self):
        return self._form


def _controller(contact):
    """The course controller with the visitor resolved to `contact` (None = guest)."""
    ctrl = CourseControllerWebsite()
    ctrl._preview_mode = False

    async def current_contact():
        return contact

    async def no_db_selection(*args, **kwargs):
        return None

    ctrl._elearning_current_contact = current_contact
    ctrl._handle_database_selection = no_db_selection
    return ctrl


class TestQuizCannotBeSelfCompleted(ElearningTestBase):
    async def _quiz_course(self):
        course = await self._course(passing_policy="All quizzes passed", state="Published")
        await course.update(certificate_report=None)
        section = await self._section(course)
        page = await self._lesson(section, title="Read Me", content_type="Web Page")
        quiz = await self._lesson(section, title="Final Quiz", content_type="Quiz")
        learner = await self._contact("Quiz Skipper")
        enrollment = await self._enroll(course, learner)
        return page, quiz, learner, enrollment

    async def test_mark_complete_refuses_a_quiz_lesson(self):
        page, quiz, learner, enrollment = await self._quiz_course()
        ctrl = _controller(learner)
        await ctrl.lesson_complete(_FakeRequest(), page.id)

        response = await ctrl.lesson_complete(_FakeRequest(), quiz.id)
        self.assertEqual(response.status_code, 403)
        enrollment = await get_model("Enrollment").filter(id=enrollment.id).first()
        self.assertNotIn(enrollment.state, ("Completed", "Certified"))
        done = await get_model("LessonProgress").filter(lesson=quiz.id, state="Completed").count()
        self.assertEqual(done, 0)

    async def test_watch_progress_refuses_a_quiz_lesson(self):
        page, quiz, learner, enrollment = await self._quiz_course()
        ctrl = _controller(learner)
        await ctrl.lesson_complete(_FakeRequest(), page.id)

        response = await ctrl.lesson_progress(_FakeRequest(body={"seconds": 600, "pct": 100}), quiz.id)
        self.assertEqual(response.status_code, 403)
        enrollment = await get_model("Enrollment").filter(id=enrollment.id).first()
        self.assertNotIn(enrollment.state, ("Completed", "Certified"))

    async def test_a_page_lesson_is_still_marked_complete(self):
        page, quiz, learner, enrollment = await self._quiz_course()
        response = await _controller(learner).lesson_complete(_FakeRequest(), page.id)
        self.assertEqual(response.status_code, 200)
        done = await get_model("LessonProgress").filter(lesson=page.id, state="Completed").count()
        self.assertEqual(done, 1)

    async def test_completion_channel_per_type(self):
        section = await self._section(await self._course())
        quiz = await self._lesson(section, title="Q", content_type="Quiz")
        video = await self._lesson(section, title="V", content_type="Video")
        pdf = await self._lesson(section, title="P", content_type="PDF")
        self.assertFalse(quiz.learner_may_mark_complete())
        self.assertFalse(quiz.reports_watch_progress())
        self.assertFalse(video.learner_may_mark_complete())
        self.assertTrue(video.reports_watch_progress())
        self.assertTrue(pdf.learner_may_mark_complete())
        self.assertFalse(pdf.reports_watch_progress())


class TestSelfEnrollmentRule(ElearningTestBase):
    async def test_invite_only_course_refuses_self_enrollment(self):
        course = await self._course(access_mode="Invite only", allow_self_enroll=True, state="Published")
        learner = await self._contact("Uninvited")
        with self.assertRaises(HTTPException) as caught:
            await _controller(learner).course_enroll(_FakeRequest(), course.slug)
        self.assertEqual(caught.exception.status_code, 403)
        count = await get_model("Enrollment").filter(course=course.id, student=learner.id).count()
        self.assertEqual(count, 0)

    async def test_open_course_still_self_enrolls(self):
        course = await self._course(access_mode="Enrolled only", allow_self_enroll=True, state="Published")
        learner = await self._contact("Welcome Learner")
        await _controller(learner).course_enroll(_FakeRequest(), course.slug)
        count = await get_model("Enrollment").filter(course=course.id, student=learner.id).count()
        self.assertEqual(count, 1)


class TestLessonComments(ElearningTestBase):
    async def _lesson_on(self, access_mode):
        course = await self._course(access_mode=access_mode, state="Published")
        section = await self._section(course)
        lesson = await self._lesson(section, title="Discuss Me", slug=f"discuss-{course.id}")
        return course, lesson

    async def _post(self, contact, course, lesson, **form):
        form.setdefault("content", "A question about this lesson.")
        await _controller(contact).lesson_comment(_FakeRequest(form=form), course.slug, lesson.slug)
        return await get_model("CourseComment").filter(lesson=lesson.id).all()

    async def test_a_learner_cannot_post_under_another_name(self):
        course, lesson = await self._lesson_on("Enrolled only")
        learner = (await get_model("Contact").create([{"name": "Real Learner", "email": "real@example.com"}]))[0]
        await self._enroll(course, learner)
        comments = await self._post(
            learner, course, lesson, author_name="The CEO", author_email="ceo@example.com",
        )
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0].author_name, "Real Learner")
        self.assertEqual(comments[0].author_email, "real@example.com")

    async def test_a_guest_cannot_comment(self):
        course, lesson = await self._lesson_on("Public")
        comments = await self._post(None, course, lesson, author_name="Drive-by", author_email="x@example.com")
        self.assertEqual(comments, [])

    async def test_a_gated_lesson_needs_enrollment(self):
        course, lesson = await self._lesson_on("Enrolled only")
        outsider = await self._contact("Not Enrolled")
        self.assertEqual(await self._post(outsider, course, lesson), [])

    async def test_a_public_course_is_open_to_signed_in_learners(self):
        course, lesson = await self._lesson_on("Public")
        visitor = await self._contact("Public Reader")
        self.assertEqual(len(await self._post(visitor, course, lesson)), 1)
