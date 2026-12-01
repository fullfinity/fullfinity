# SPDX-License-Identifier: Apache-2.0
"""elearning ↔ surveys bridge — a quiz lesson (or final exam) is a Survey.

Additive: extends the base survey models via ``__inherit__`` and hooks the
documented ``Survey._on_response_completed`` seam so that completing a linked
survey — via *any* route (the elearning player, a direct link, a seed) — marks
the learner's ``LessonProgress`` and advances their enrollment. No surveys code
is patched.
"""

from fullfinity.engine.base import *


class SurveyElearning(Model):
    __inherit__ = "Survey"

    async def _courses_examined(self):
        """The courses this survey is a quiz or the final exam of."""
        Course = get_model("Course")
        ids = {lesson.course_id for lesson in await get_model("Lesson").filter(quiz=self.id).all()}
        ids |= {course.id for course in await Course.filter(final_exam=self.id).all()}
        return await Course.filter(Q(id__in=list(ids))).all() if ids else []

    async def needs_sitting(self):
        if await super().needs_sitting():
            return True
        return any(course.max_attempts or course.retake_wait_days
                   for course in await self._courses_examined())

    async def _sitting_refusal(self, respondent):
        """A course's quiz or exam is taken by its enrolled learners, within the course's
        attempt rules — whichever page the learner opened it from."""
        reason = await super()._sitting_refusal(respondent)
        if reason:
            return reason
        Enrollment = get_model("Enrollment")
        for course in await self._courses_examined():
            if not respondent:
                return t("Sign in to take this.")
            enrollment = await Enrollment.filter(course=course.id, student=respondent.id).first()
            if not enrollment:
                return t("Enroll in {course} to take this.", course=course.title)
            reason = await enrollment.attempt_refusal(self, course)
            if reason:
                return reason
        return None

    async def _on_response_completed(self, response):
        await super()._on_response_completed(response)
        # Only identified submissions (Invited / Logged-in) carry a learner.
        if not response.respondent_id:
            return
        await self._sync_elearning_progress(response)

    async def _sync_elearning_progress(self, response):
        Lesson = get_model("Lesson")
        Enrollment = get_model("Enrollment")
        LessonProgress = get_model("LessonProgress")

        # Quiz-lesson path: upsert the learner's progress for every lesson this
        # survey gates, record the attempt, and complete it on a pass.
        lessons = await Lesson.filter(quiz=self.id).all()
        for lesson in lessons:
            enrollment = await Enrollment.filter(
                course=lesson.course_id, student=response.respondent_id,
            ).first()
            if not enrollment:
                continue
            progress = await LessonProgress.filter(enrollment=enrollment.id, lesson=lesson.id).first()
            if progress is None:
                progress = (await LessonProgress.create([{
                    "enrollment": enrollment.id, "lesson": lesson.id,
                }]))[0]
            await progress.update(quiz_response=response.id, attempts=progress.attempts + 1)
            await response.update(enrollment=enrollment.id, lesson=lesson.id)
            if response.is_passed:
                await progress.mark_complete()

        # Final-exam path: a pass may satisfy a "Final exam only" course.
        Course = get_model("Course")
        courses = await Course.filter(final_exam=self.id).all()
        for course in courses:
            enrollment = await Enrollment.filter(
                course=course.id, student=response.respondent_id,
            ).first()
            if enrollment:
                await response.update(enrollment=enrollment.id)
                await enrollment.sync_progress()


class SurveyResponseElearning(Model):
    __inherit__ = "SurveyResponse"

    enrollment = ManyToOne(
        "Enrollment", related_name="quiz_responses", on_delete="SET NULL", description="Enrollment",
    )
    lesson = ManyToOne(
        "Lesson", related_name="quiz_responses", on_delete="SET NULL", description="Lesson",
    )
