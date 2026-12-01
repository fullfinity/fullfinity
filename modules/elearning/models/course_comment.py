# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

# A learner's posting budget: comments per rolling window. Generous for a real discussion,
# a wall for a script flooding a lesson (or the moderation queue) from one account.
_COMMENT_RATE_LIMIT = 20
_COMMENT_RATE_WINDOW_SECONDS = 3600


class CourseComment(Model):
    """A learner's question or note on a lesson — course-scoped discussion.

    Unlike a standalone forum, discussion here has built-in context (a specific
    lesson) and a motivated audience (enrolled learners), so threads stay warm.
    New comments are Approved by default; enabling moderation in Configuration
    holds them Pending until a manager approves.
    """

    _verbose_name = "Course Comment"
    # `status` is a moderation flag (Pending/Approved/Spam), not a workflow. Nothing locks: a
    # moderator flips it either way.
    _controlled_edits = []
    _order_by = ["created_date ASC"]
    _name_field = "author_name"

    lesson = ManyToOne("Lesson", related_name="comments", on_delete="CASCADE", required=True, description="Lesson")
    course = ManyToOne("Course", related_name="comments", on_delete="CASCADE", required=True, description="Course")
    parent = ManyToOne("CourseComment", related_name="replies", on_delete="CASCADE", description="In Reply To")
    replies = OneToMany(related_model="CourseComment", related_name="parent", description="Replies")

    student = ManyToOne("Contact", related_name="course_comments", on_delete="SET NULL", description="Learner")
    author_name = Char(max_length=120, required=True, description="Name")
    author_email = Char(max_length=255, description="Email")
    content = Text(required=True, description="Comment")
    status = Selection(choices=["Pending", "Approved", "Spam"], default="Approved", description="Status")

    async def action_approve(self):
        await self.update(status="Approved")

    async def action_mark_spam(self):
        await self.update(status="Spam")

    async def comment_refusal(cls, lesson, student):
        """Why ``student`` may NOT comment on ``lesson`` — ``None`` when they may.

        The one rule the submit path enforces and the lesson page reads to decide whether
        to offer the form: a comment is signed by a learner, and a course that is not
        Public is discussed only by the learners enrolled in it.
        """
        if student is None:
            return t("Sign in to join the discussion.")
        await lesson.fetch_related("course")
        if lesson.course.access_mode != "Public":
            enrolled = await get_model("Enrollment").filter(
                course=lesson.course_id, student=student.id,
            ).count()
            if not enrolled:
                return t("Enroll in this course to join its discussion.")
        return None

    async def submit(cls, lesson, student, content):
        """Create ``student``'s comment on a lesson (used by the public/portal submit route).

        The author's name and email are the learner's own — never typed in — so a comment
        cannot be posted under someone else's identity. Honors the global moderation
        toggle: Pending when moderation is on, else Approved. Returns the created comment.
        """
        if not lesson:
            raise UserError(t("Comment must be attached to a lesson."))
        refusal = await cls.comment_refusal(lesson, student)
        if refusal:
            raise UserError(refusal)
        if not (content or "").strip():
            raise UserError(t("Comment cannot be empty."))
        if not (student.name or "").strip():
            raise UserError(t("Add your name to your profile before commenting."))

        # A rolling window per learner, shared across workers (a query over comments would
        # cost on every post and miss a burst racing across processes).
        store = env_ctx.get().valstore("elearning")
        key = f"comment_rate:{student.id}"
        if await store.hit(key, _COMMENT_RATE_LIMIT, _COMMENT_RATE_WINDOW_SECONDS):
            raise UserError(t("You're commenting faster than this course allows. Please wait a while and try again."))

        Configuration = get_model("Configuration")
        moderate = await Configuration.get_config("elearning_moderate_comments") or False

        await lesson.fetch_related("course")
        comment = await cls.create(
            lesson=lesson,
            course=lesson.course,
            student=student,
            author_name=student.name.strip()[:120],
            author_email=(student.email or "").strip()[:255] or None,
            content=content.strip(),
            status="Pending" if moderate else "Approved",
        )
        return comment[0]
