# SPDX-License-Identifier: Apache-2.0
"""A Public course still offers enrolment.

Anyone may read a Public course's lessons, but only an enrolment records progress, lets a
quiz with attempt rules be taken and earns the certificate. The course page used to show a
Public course's visitors "Start Learning" and nothing else — so a signed-in learner could
never enroll, and a quiz with attempt rules told them "Enroll in … to take this" on a page
with no way to do it.

Run: ./fullfinity-server -c config.yaml test --module elearning -k test_public_course_enroll
"""

from types import SimpleNamespace

from fullfinity.engine.testing import TestCase


def _render(access_mode, logged_in, enroll_refusal=None):
    from fullfinity.modules.elearning.routes.course import elearning_jinja_env

    lesson = SimpleNamespace(id=1, slug="intro", title="Intro", content_type="Web Page",
                             is_preview=False, duration_minutes=0)
    course = SimpleNamespace(
        title="Safety", slug="safety", access_mode=access_mode, category=None,
        is_certification=True, subtitle="", description="", lesson_count=1,
        enrollment_count=0, final_exam=None, image=None,
    )
    return elearning_jinja_env.get_template("course_detail.jinja").render(
        course=course, outline=[{"section": SimpleNamespace(id=1, title="One"), "lessons": [lesson]}],
        enrollment=None, is_enrolled=False, completed_ids=set(), logged_in=logged_in,
        enroll_refusal=enroll_refusal,
    )


class TestPublicCourseEnroll(TestCase):
    async def test_signed_in_learner_can_enroll_in_a_public_course(self):
        html = _render("Public", logged_in=True)
        self.assertIn("/courses/safety/intro", html)          # still readable straight away
        self.assertIn('action="/courses/safety/enroll"', html)  # and enrollable

    async def test_guest_is_offered_to_log_in_to_enroll(self):
        html = _render("Public", logged_in=False)
        self.assertIn("/login?next=/courses/safety", html)

    async def test_no_enroll_button_when_self_enrollment_is_refused(self):
        html = _render("Public", logged_in=True, enroll_refusal={"message": "Arranged by the team."})
        self.assertNotIn('action="/courses/safety/enroll"', html)
        self.assertIn("/courses/safety/intro", html)
