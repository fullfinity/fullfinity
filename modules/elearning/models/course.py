# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._helpers import slugify

ACCESS_MODES = ["Public", "Enrolled only", "Invite only"]
COURSE_STATES = ["Draft", "Published", "Retired"]
PASSING_POLICIES = ["All quizzes passed", "Final exam only"]


class Course(Model):
    """A structured learning track: ordered sections of lessons (video / web page /
    PDF / quiz), optionally gated and leading to a certificate.

    A course reuses the ``surveys`` engine for every graded step — each quiz lesson
    and the optional final exam is a ``Survey`` — so this module owns *structure,
    enrollment and progress*, never a second assessment engine.
    """

    _verbose_name = "Course"
    # Publishing is visibility, not a settlement: a published course is a live catalogue
    # entry its author keeps revising, and a retired one can be revised and republished.
    # Nothing locks.
    _controlled_edits = []
    _name_field = "title"
    _collaborate = True
    _track = True
    _order_by = ["created_date DESC"]

    title = Char(max_length=255, required=True, index=True, description="Title")
    slug = Char(
        max_length=255, unique=True, required=True, calculate="compute_slug", store=True, readonly=False,
        description="URL Slug",
    )
    subtitle = Char(max_length=255, description="Subtitle", track=False)
    description = Text(description="Description")
    image = File(description="Cover Image", public=True)

    state = Selection(choices=COURSE_STATES, default="Draft", required=True, description="Status")
    access_mode = Selection(
        choices=ACCESS_MODES, default="Enrolled only", required=True, description="Access",
        hint="Public: anyone can view lessons.\nEnrolled only: must enroll first.\nInvite only: manager enrolls.",
    )
    allow_self_enroll = Boolean(
        default=True, description="Allow Self-Enrollment",
        hint="Let logged-in learners enroll themselves from the catalog.",
    )
    max_attempts = Integer(
        default=0, description="Max Attempts",
        hint="Attempts allowed at each quiz and at the final exam. 0 = unlimited. An attempt counts "
             "from the moment it is started, so leaving one unfinished does not give it back.",
    )
    attempt_period_days = Integer(
        nullable=True, description="Attempts Counted Over (days)",
        hint="Count attempts over this many days, so a learner who used them up can try again "
             "later. Blank counts every attempt. A new certificate starts the count afresh.",
    )
    retake_wait_days = Integer(
        default=0, description="Wait After a Failed Attempt (days)",
        hint="How long a learner waits before trying again after failing. 0 = no wait.",
    )

    category = ManyToOne("CourseCategory", related_name="courses", on_delete="SET NULL", description="Category")
    author = ManyToOne(
        "User",
        related_name="authored_courses",
        on_delete="SET NULL",
        description="Author",
        filter="Q(groups__identifier='core_internal')",
    )
    # A course is created for the author's company, and may be made SHARED by clearing it: a
    # catalogue every company of the group offers (a partner certification is the program's,
    # not one entity's) — the same blank-is-shared rule as any other master data.
    company = ManyToOne(
        "Company", related_name="courses", on_delete="CASCADE",
        default=lambda self: get_user_company(self), description="Company",
        hint="Leave blank to offer the course in every company.",
    )

    # Certification
    is_certification = Boolean(
        default=False, description="Certification",
        hint="Issue a certificate when the learner meets the passing policy.",
    )
    passing_policy = Selection(
        choices=PASSING_POLICIES, default="All quizzes passed", description="Passing Policy",
    )
    final_exam = ManyToOne(
        "Survey", related_name="final_exam_courses", on_delete="SET NULL",
        description="Final Exam", hint="The graded survey used when passing policy is 'Final exam only'.",
    )
    certificate_report = ManyToOne(
        "ReportAction", related_name="certification_courses", on_delete="SET NULL",
        description="Certificate Template",
        default=lambda self: self._default_certificate(),
        # A certificate is rendered against the learner's enrolment — that is where the
        # name, the course and the completion date come from. Unscoped, the picker offered
        # every report in the database (invoices, pick lists), each of which would render
        # blank or fail outright.
        filter="Q(model__model='Enrollment')",
    )

    async def _default_certificate(self):
        # New courses start with a working certificate template so a certification course
        # isn't blank out of the box (editable per course). Resolve: the company-wide
        # override (Settings → eLearning) → the certificate template the module ships in
        # templates/, by its stable identifier. Never "first ReportAction" — that would
        # grab an unrelated report (an invoice PDF, etc.).
        ReportAction = get_model("ReportAction")
        company = await get_user_company(self)
        rid = await get_model("Configuration").get_config(
            "elearning_default_certificate", company.id if company else None
        )
        if rid:
            report = await ReportAction.filter(id=rid).first()
            if report:
                return report
        return await ReportAction.filter(identifier="course_certificate_report").first()
    certificate_validity_months = Integer(
        default=0, description="Certificate Valid For (months)",
        hint="Months until a certificate expires and requires recertification. 0 = never expires.",
    )

    # Structure
    sections = OneToMany(related_model="CourseSection", related_name="course", description="Sections", clone=True)
    # Deliberately NOT cloneable: a Lesson is reachable both directly (course) and through
    # its section, so cloning both paths would copy every lesson twice. Lessons travel with
    # their section instead.
    lessons = OneToMany(related_model="Lesson", related_name="course", description="Lessons")
    enrollments = OneToMany(related_model="Enrollment", related_name="course", description="Enrollments")

    # Rolled-up stats (stored so List/Kanban/dashboards read them cheaply).
    lesson_count = Integer(default=0, aggregate=Count("lessons"), store=True, description="Lessons")
    # Three statistics over ONE relation: they share a synthesised compute, so they ride
    # in a single grouped query with a FILTER clause each and no enrolment row is fetched.
    # The rate is then arithmetic over two stored integers rather than a second pass over
    # materialised children.
    enrollment_count = Integer(
        default=0, aggregate=Count("enrollments"), store=True, description="Enrollments"
    )
    completed_count = Integer(
        default=0,
        aggregate=Count("enrollments", filter=Q(state__in=["Completed", "Certified", "Expired"])),
        store=True,
        description="Completed",
        hint="Enrollments that reached an end state — completed, certified or expired.",
    )
    certified_count = Integer(
        default=0,
        aggregate=Count("enrollments", filter=Q(state="Certified")),
        store=True,
        description="Certified",
    )
    completion_rate = Float(default=0.0, calculate="_compute_completion_rate", store=True, description="Completion Rate")

    @Model.calculate("enrollment_count", "completed_count")
    async def _compute_completion_rate(self):
        for course in self:
            total = course.enrollment_count
            course.completion_rate = (course.completed_count / total * 100.0) if total else 0.0

    @Model.validate("slug")
    async def validate_slug(self):
        if self.slug and not _is_valid_slug(self.slug):
            raise UserError("Slug must contain only lowercase letters, numbers, and hyphens")

    @Model.calculate("title")
    async def compute_slug(self):
        """The address starts from the title; once it has one, renaming never moves it."""
        for course in self:
            course.slug = course.slug or slugify(course.title)

    # ------------------------------------------------------------------ enrollment
    async def self_enrollment_refusal(self):
        """Why a learner may NOT enroll themselves in this course — ``None`` when they may.

        The one rule the enroll route enforces and the course page reads to decide what
        to offer. Returns ``{"message": …, "url": …, "url_label": …}`` (url optional) so
        a way in that does exist (buying the course) can be offered instead.
        """
        if self.access_mode == "Invite only":
            return {"message": t("This course is open by invitation only.")}
        site_allows = await get_model("Configuration").get_config("elearning_allow_self_enroll")
        if not self.allow_self_enroll or site_allows is False:
            return {"message": t("Enrollment in this course is arranged by the course team.")}
        return None

    # ------------------------------------------------------------------ actions
    async def action_publish(self):
        for course in self:
            course.state = "Published"
        await self.save()

    async def action_retire(self):
        for course in self:
            course.state = "Retired"
        await self.save()

    async def action_preview(self):
        """Open the public course page (preview mode shows it even in Draft)."""
        return {"type": "url", "url": f"/courses/{self.slug}?preview=1", "target": "new"}


class CourseSection(Model):
    """A chapter — an ordered grouping of lessons within a course."""

    _verbose_name = "Course Section"
    _name_field = "title"
    _order_by = ["sequence ASC", "id ASC"]

    course = ManyToOne("Course", related_name="sections", on_delete="CASCADE", required=True, description="Course")
    title = Char(max_length=255, required=True, description="Title")
    sequence = Integer(default=10, description="Sequence")

    lessons = OneToMany(
        related_model="Lesson", related_name="section", description="Lessons", clone=True
    )
    lesson_count = Integer(default=0, aggregate=Count("lessons"), store=True, description="Lessons")


def _is_valid_slug(slug):
    import re

    return bool(re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", slug))
