# SPDX-License-Identifier: Apache-2.0
import base64
import secrets
from datetime import datetime, timedelta

from fullfinity.engine.jinja_filters import format_localized

from fullfinity.engine.base import *

ENROLLMENT_STATES = ["Enrolled", "In Progress", "Completed", "Certified", "Expired"]
ENROLLMENT_SOURCES = ["Manual", "Self", "Purchased", "Invited"]
PROGRESS_STATES = ["Not Started", "In Progress", "Completed"]

# How close to its expiry a certificate may be renewed by passing the exam again, and when the
# holder is reminded to. Earlier than this, the exam is closed to them: they already hold it.
RENEWAL_WINDOW_DAYS = 60


class Enrollment(Model):
    """One learner's participation in one course.

    The learner is a ``Contact`` — the same shape whether they're an external
    partner or an internal employee, so partner-certification and internal
    training run on one engine. ``partner_org`` groups external learners for
    org-level completion rollups; the internal (Employee) lens is layered on by
    the ``elearning_hr`` bridge, never wired here.
    """

    _verbose_name = "Enrollment"
    # `state` is a progress tracker the system advances as lessons complete and certificates
    # are issued, renewed and expire — rewritten on Certified/Expired rows by renewal. Nothing
    # locks: the issued certificate itself is a frozen PDF attachment.
    _controlled_edits = []
    _name_field = "name"
    _order_by = ["enrolled_on DESC"]
    _track = True
    _collaborate = True
    _follow_fields = ["student"]

    name = Char(max_length=255, calculate="_compute_name", store=True, description="Name")
    course = ManyToOne("Course", related_name="enrollments", on_delete="CASCADE", required=True, description="Course")
    student = ManyToOne(
        "Contact",
        related_name="enrollments",
        on_delete="CASCADE",
        required=True,
        description="Learner",
        filter="Q(entity_type='Person')",
        searchable=True,
    )
    partner_org = ManyToOne(
        "Contact", related_name="member_enrollments", on_delete="SET NULL",
        description="Partner Organization", hint="The learner's organization, for org-level completion reporting.",
        filter="Q(entity_type='Company')",
    )

    state = Selection(choices=ENROLLMENT_STATES, default="Enrolled", required=True, description="Status")
    source = Selection(choices=ENROLLMENT_SOURCES, default="Manual", description="Source")
    enrolled_on = Datetime(default=lambda self: utc_now(), description="Enrolled On")
    completed_on = Datetime(description="Completed On")
    progress_pct = Float(default=0.0, calculate="_compute_progress", store=True, description="Progress %")

    # Certification
    certificate = ManyToOne(
        "Attachment", related_name="course_certificates", on_delete="SET NULL", description="Certificate",
    )
    certified_on = Datetime(description="Certified On")
    certificate_expires_on = Datetime(description="Certificate Expires")
    public_token = Char(max_length=64, index=True, description="Verification Token")

    lesson_progress = OneToMany(related_model="LessonProgress", related_name="enrollment", description="Lesson Progress")
    renewal_reminded_on = Datetime(
        readonly=True, description="Renewal Reminder Sent",
        hint="When the learner was reminded that their certificate expires soon. Cleared when it "
             "is renewed.",
    )

    _unique_together = [("course", "student")]

    async def create(cls, records):
        for record in records:
            if not record.get("public_token"):
                record["public_token"] = secrets.token_urlsafe(24)
        return await super().create(records)

    @Model.calculate("course", "student")
    async def _compute_name(self):
        for enrollment in self:
            course = enrollment.course.title if enrollment.course else ""
            student = enrollment.student.name if enrollment.student else ""
            enrollment.name = f"{student} — {course}".strip(" —")

    @Model.calculate("lesson_progress", "lesson_progress__state", "course")
    async def _compute_progress(self):
        for enrollment in self:
            required = await get_model("Lesson").filter(
                course=enrollment.course_id, is_required=True,
            ).count()
            done = sum(
                1 for p in (enrollment.lesson_progress or []) if p.state == "Completed"
            )
            enrollment.progress_pct = (done / required * 100.0) if required else 0.0

    # ------------------------------------------------------------------ progression
    async def sync_progress(self):
        """Recompute progress + advance state, issuing a certificate when earned.

        Called after any lesson is marked complete (video watched, quiz passed).
        Idempotent — safe to call repeatedly.
        """
        for enrollment in self:
            await enrollment.fetch_related("course", "lesson_progress")
            course = enrollment.course
            required = await get_model("Lesson").filter(course=course.id, is_required=True).count()
            done = sum(1 for p in (enrollment.lesson_progress or []) if p.state == "Completed")
            progress = (done / required * 100.0) if required else 0.0

            vals = {"progress_pct": progress}
            # A course with no required lessons is "done" only when its final exam is what it
            # asks for: otherwise an empty course would complete on enrolment.
            exam_only = course.passing_policy == "Final exam only" and bool(course.final_exam_id)
            all_lessons_done = done >= required and (required > 0 or exam_only)

            if enrollment.state in ("Enrolled",) and done > 0:
                vals["state"] = "In Progress"

            # A certificate that is held, or lapsed, is renewed by passing the final exam again —
            # a pass newer than the certificate. Without that a recertification was graded and
            # then silently changed nothing.
            renewing = (
                enrollment.state in ("Certified", "Expired")
                and await enrollment._renewed_since(course, enrollment.certified_on)
            )
            if all_lessons_done and (enrollment.state not in ("Certified", "Expired") or renewing):
                if await enrollment._passing_policy_met(course):
                    vals["state"] = "Completed"
                    vals["completed_on"] = utc_now()

            await enrollment.update(**vals)

            if vals.get("state") == "Completed" and course.is_certification and course.certificate_report_id:
                await enrollment.issue_course_certificate()

    async def _renewed_since(self, course, since):
        """Whether the learner has passed again what the course certifies on, since `since`.

        A course with a final exam renews on a pass of it. One certified on its quizzes renews
        when every required quiz has been passed again — without that, an expired certificate of
        a quiz-only course could never be renewed: the quizzes were already complete, so passing
        them again changed nothing.
        """
        if course.final_exam_id:
            return await self._passed_final_since(course, since)
        if course.passing_policy != "All quizzes passed":
            return False
        quiz_ids = {lesson.quiz_id for lesson in await get_model("Lesson").filter(
            course=course.id, is_required=True, content_type="Quiz").all() if lesson.quiz_id}
        if not quiz_ids:
            return False
        query = (Q(survey__in=list(quiz_ids)) & Q(respondent=self.student_id) & Q(state="Completed")
                 & Q(is_passed=True))
        if since:
            query = query & Q(completed_at__gt=since)
        passed = {r.survey_id for r in await get_model("SurveyResponse").filter(query).all()}
        return quiz_ids <= passed

    def renews_by_final_exam(self):
        """Whether this enrolment's certificate is renewed by its course's final exam (else by
        passing its quizzes again). Needs `course` fetched."""
        return bool(self.course.final_exam_id)

    async def _passed_final_since(self, course, since):
        query = Q(survey=course.final_exam_id) & Q(respondent=self.student_id) & Q(
            state="Completed") & Q(is_passed=True)
        if since:
            query = query & Q(completed_at__gt=since)
        return await get_model("SurveyResponse").filter(query).exists()

    # ------------------------------------------------------------------ attempts
    async def attempt_refusal(self, survey, course):
        """Why this learner may not start an attempt at `survey` (a quiz or the final exam of
        `course`) now, or None.

        The course's rules, in the order a learner would want to hear them: a certificate already
        held, every attempt used, and the wait after a failed one. Modules that charge for an
        attempt extend this — calling it first, so a learner is never asked to pay for an attempt
        the course would not allow anyway.
        """
        now = utc_now()
        is_final = course.final_exam_id == survey.id
        if is_final and self.state == "Certified" and (
            not self.certificate_expires_on
            or self.certificate_expires_on - now > timedelta(days=RENEWAL_WINDOW_DAYS)
        ):
            if self.certificate_expires_on:
                return t("You are certified until {date}. You can renew from {renew}.",
                         date=readable_date(self.certificate_expires_on),
                         renew=readable_date(self.certificate_expires_on - timedelta(days=RENEWAL_WINDOW_DAYS)))
            return t("You already hold this certificate.")

        attempts = await self.attempts_at(survey, course)
        if course.max_attempts and len(attempts) >= course.max_attempts:
            if course.attempt_period_days:
                # The count falls below the limit when enough of the oldest leave the window.
                reopens = attempts[len(attempts) - course.max_attempts].started_at + timedelta(
                    days=course.attempt_period_days)
                return t_plural(
                    "You have used your {count} attempt. The next one opens on {date}.",
                    "You have used all {count} attempts. The next one opens on {date}.",
                    count=course.max_attempts, date=readable_date(reopens),
                )
            return t_plural(
                "You have used your {count} attempt.",
                "You have used all {count} attempts.",
                count=course.max_attempts,
            )

        finished = [a for a in attempts if a.state == "Completed" and a.completed_at]
        if course.retake_wait_days and finished:
            last = max(finished, key=lambda a: a.completed_at)
            retry = last.completed_at + timedelta(days=course.retake_wait_days)
            if not last.is_passed and retry > now:
                return t("You can try again on {date}.", date=readable_date(retry))
        return None

    async def attempts_at(self, survey, course):
        """The attempts that count against the course's limit, oldest first: started (an
        unfinished attempt counts), by this learner, within the counting period — and, for the
        final exam, since their current certificate, so a renewal starts with a full allowance."""
        query = (Q(survey=survey.id) & Q(respondent=self.student_id) & Q(started_at__isnull=False)
                 & Q(is_test=False))
        since = []
        if course.final_exam_id == survey.id and self.certified_on:
            since.append(self.certified_on)
        if course.attempt_period_days:
            since.append(utc_now() - timedelta(days=course.attempt_period_days))
        if since:
            query = query & Q(started_at__gte=max(since))
        return await get_model("SurveyResponse").filter(query).order_by("started_at ASC").all()

    async def cron_remind_renewals(cls):
        """Remind certificate holders, once, that their certificate expires soon and how to
        renew it — before it lapses, while renewing is still a single exam."""
        now = utc_now()
        due = await cls.filter(
            Q(state="Certified") & Q(certificate_expires_on__isnull=False)
            & Q(certificate_expires_on__lte=now + timedelta(days=RENEWAL_WINDOW_DAYS))
            & Q(renewal_reminded_on__isnull=True)
        ).prefetch_related("student", "course").all()
        template = await get_model("EmailTemplate").filter(
            identifier="elearning_certificate_renewal_template").first() if due else None
        sent = 0
        for enrollment in due:
            student = enrollment.student
            if not template or not student or not student.email:
                continue
            base_url = (await get_app_config("base_url", enrollment.course.company_id) or "").rstrip("/")
            rendered = await template.render_template(
                template, "Enrollment", enrollment.id, extra_context={
                    "learner_name": student.name,
                    "course_title": enrollment.course.title,
                    "expires_on": readable_date(enrollment.certificate_expires_on),
                    "course_url": f"{base_url}/courses/{enrollment.course.slug}",
                    "renew_by_final_exam": enrollment.renews_by_final_exam(),
                },
            )
            await get_model("Message").queue_email(
                author=None, contact_emails=[student.email],
                subject=rendered["subject"], body=rendered["content"],
                layout="Branded", company=enrollment.course.company_id,
                model="Enrollment", document=enrollment.id,
            )
            await enrollment.update(renewal_reminded_on=now)
            sent += 1
        return sent

    async def _passing_policy_met(self, course):
        """Whether the learner has satisfied the course's passing policy."""
        if course.passing_policy == "Final exam only":
            if not course.final_exam_id:
                return True
            SurveyResponse = get_model("SurveyResponse")
            passed = await SurveyResponse.filter(
                survey=course.final_exam_id, respondent=self.student_id,
                state="Completed", is_passed=True,
            ).count()
            return passed > 0
        # "All quizzes passed": every required quiz lesson has a completed progress row.
        quiz_lessons = await get_model("Lesson").filter(
            course=course.id, is_required=True, content_type="Quiz",
        ).all()
        if not quiz_lessons:
            return True
        await self.fetch_related("lesson_progress")
        done_lesson_ids = {p.lesson_id for p in (self.lesson_progress or []) if p.state == "Completed"}
        return all(l.id in done_lesson_ids for l in quiz_lessons)

    async def issue_course_certificate(self):
        """Render and freeze the course certificate PDF, set certified state + expiry.

        Rendered as whoever is acting — the learner who just passed, or, with nobody signed in
        (a scheduled job grading an exam whose time ran out), as the course's company.
        """
        from fullfinity.engine.reports import generate_pdf_bytes
        from dateutil.relativedelta import relativedelta

        for enrollment in self:
            await enrollment.fetch_related("course")
            course = enrollment.course
            if not course or not course.certificate_report_id:
                continue

            content, filename, _media = await generate_pdf_bytes(
                course.certificate_report_id, model="Enrollment", instance_ids=[enrollment.id],
                company_id=course.company_id,
            )
            attachment_id = await get_model("Attachment").create_from_file(
                base64.b64encode(content), filename or "certificate.pdf",
                model="Enrollment", record=enrollment.id, field="certificate", is_public=False,
            )
            certified_on = utc_now()
            vals = {"certificate": attachment_id, "certified_on": certified_on, "state": "Certified",
                    "renewal_reminded_on": None, "certificate_expires_on": None}
            if course.certificate_validity_months:
                vals["certificate_expires_on"] = certified_on + relativedelta(
                    months=course.certificate_validity_months,
                )
            await enrollment.update(**vals)

    async def report_certificate_data(self):
        """Extra data merged (under ``report.*``) into the course certificate template."""
        await self.fetch_related("course", "student")
        return {
            "course_title": self.course.title if self.course else "",
            "student_name": self.student.name if self.student else "Learner",
            "completed_on": format_localized(self.completed_on, "%d %B %Y") if self.completed_on else "",
            "certified_on": format_localized(self.certified_on, "%d %B %Y") if self.certified_on else "",
            "expires_on": format_localized(self.certificate_expires_on, "%d %B %Y") if self.certificate_expires_on else "",
            "verification_url": f"/verify/{self.public_token}",
        }

    @classmethod
    async def expire_certificates(cls):
        """Cron: flip Certified enrollments to Expired once their validity lapses."""
        now = utc_now()
        # A NULL expiry never matches `__lte` (SQL NULL comparison), so a
        # never-expiring certificate is naturally excluded — no explicit guard.
        due = await cls.filter(
            Q(state="Certified") & Q(certificate_expires_on__lte=now),
        ).all()
        for enrollment in due:
            await enrollment.update(state="Expired")
        return len(due)


class LessonProgress(Model):
    """A learner's progress through one lesson (the per-lesson gate state)."""

    _verbose_name = "Lesson Progress"
    # `state` is a per-lesson progress marker set by the learner's own activity. Nothing locks.
    _controlled_edits = []
    _name_field = "lesson"
    _order_by = ["id ASC"]

    enrollment = ManyToOne("Enrollment", related_name="lesson_progress", on_delete="CASCADE", required=True, description="Enrollment")
    lesson = ManyToOne("Lesson", related_name="progress", on_delete="CASCADE", required=True, description="Lesson")
    state = Selection(choices=PROGRESS_STATES, default="Not Started", required=True, description="Status")
    completed_on = Datetime(description="Completed On")

    # Video resume + completion gate
    watch_seconds = Integer(default=0, description="Watched (s)")
    watch_pct = Float(default=0.0, description="Watched %")

    # Quiz link
    quiz_response = ManyToOne(
        "SurveyResponse", related_name="lesson_progress", on_delete="SET NULL", description="Quiz Attempt",
    )
    attempts = Integer(default=0, description="Attempts")

    _unique_together = [("enrollment", "lesson")]

    async def mark_complete(self):
        """Mark this lesson complete and re-sync the parent enrollment."""
        for progress in self:
            if progress.state != "Completed":
                await progress.update(state="Completed", completed_on=utc_now())
            await progress.fetch_related("enrollment")
            if progress.enrollment:
                await progress.enrollment.sync_progress()
