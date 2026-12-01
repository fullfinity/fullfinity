# SPDX-License-Identifier: Apache-2.0
"""A restricted course's lessons and documents reach only the people allowed to see them.

Two holes, both silent:
- `?preview=1` was read straight off the query string, and preview skips the enrollment gate
  — so any visitor could read every lesson of an Enrolled-only or Invite-only course (and
  any unpublished course) by appending it. Preview is now granted through the website's
  `_load_preview_state`, i.e. to whoever edits the site.
- lesson documents were PUBLIC attachments, served to anyone counting attachment ids. They
  are private now, the lesson page signs the link after its access check, and
  `migrations.make_lesson_documents_private` (ledger `data` id=2) flips the rows written
  before — this file is that entry's fixture.

Run: ./fullfinity-server -c config.yaml test --module elearning -k test_lesson_access
"""
import base64

from fastapi import HTTPException
from fastapi.responses import RedirectResponse

from fullfinity.engine.base import get_model
from fullfinity.modules.elearning.migrations import make_lesson_documents_private
from fullfinity.modules.elearning.routes.course import CourseControllerWebsite
from fullfinity.modules.elearning.tests.test_progression import ElearningTestBase

_PDF = "doc.pdf;application/pdf;base64," + base64.b64encode(b"%PDF-1.4 test").decode()


class _Req:
    def __init__(self, **params):
        self.query_params = params
        self.headers = {}
        self.cookies = {}
        self.client = None


def _controller(groups):
    """The course controller for a visitor in `groups`, with no contact (a guest).

    Composed onto the website controller as production does (`__inherit__ = "web"`): the
    preview gate and the page helpers live there."""
    from fullfinity.modules.website.routes.web_website import WebControllerWebsite

    ctrl = type("ComposedCourseController", (CourseControllerWebsite, WebControllerWebsite), {})()

    async def no_contact():
        return None

    async def no_db_selection(*args, **kwargs):
        return None

    async def group_names():
        return groups

    async def a_website(request):
        return object()

    async def no_draft(request):
        return None

    ctrl._elearning_current_contact = no_contact
    ctrl._handle_database_selection = no_db_selection
    ctrl._group_names = group_names
    ctrl._get_website_for_request = a_website
    ctrl._load_preview_draft = no_draft
    return ctrl


class TestPreviewDoesNotOpenAGatedCourse(ElearningTestBase):
    async def _gated_lesson(self):
        course = await self._course(state="Published", access_mode="Enrolled only")
        section = await self._section(course)
        lesson = await self._lesson(section, title="Members Only", slug="members-only",
                                    content_type="Web Page")
        return course, lesson

    async def test_a_visitor_appending_preview_is_still_turned_away(self):
        course, lesson = await self._gated_lesson()
        ctrl = _controller([])

        response = await ctrl._render_lesson(_Req(preview="1"), course.slug, lesson.slug)

        self.assertIsInstance(
            response, RedirectResponse,
            "`?preview=1` served an Enrolled-only lesson to a guest — preview is for whoever "
            "edits the site, not whoever types the parameter",
        )
        self.assertEqual(response.status_code, 303)
        self.assertFalse(ctrl._preview_mode)

    async def test_a_portal_user_cannot_preview_either(self):
        course, lesson = await self._gated_lesson()
        ctrl = _controller(["core_portal"])

        response = await ctrl._render_lesson(_Req(preview="1"), course.slug, lesson.slug)

        self.assertIsInstance(response, RedirectResponse)
        self.assertFalse(ctrl._preview_mode)

    async def test_site_editors_still_get_preview(self):
        ctrl = _controller(["website_admin"])
        await ctrl._load_preview_state(_Req(preview="1"))
        self.assertTrue(ctrl._preview_mode, "the builder's own lesson preview stopped working")


class TestLessonDocumentsArePrivate(ElearningTestBase):
    async def test_a_lesson_document_is_stored_private(self):
        course = await self._course(state="Published")
        section = await self._section(course)
        lesson = await self._lesson(section, title="Handout", content_type="PDF", document=_PDF)
        lesson = await get_model("Lesson").filter(id=lesson.id).first()

        att = await get_model("Attachment").filter(id=lesson.document).first()
        self.assertFalse(att.is_public, "a restricted course's document is a public attachment")

    async def test_anonymous_filestore_request_is_refused(self):
        from fullfinity.modules.core.routes.attachment import AttachmentController

        course = await self._course(state="Published")
        section = await self._section(course)
        lesson = await self._lesson(section, title="Handout", content_type="PDF", document=_PDF)
        lesson = await get_model("Lesson").filter(id=lesson.id).first()

        with self.assertRaises(HTTPException) as caught:
            await AttachmentController().get_attachment_file(_Req(), "view", lesson.document)
        self.assertEqual(caught.exception.status_code, 401)

    async def test_migration_makes_existing_rows_private(self):
        """The `data` ledger entry: lesson documents written public become private; any other
        public attachment is left alone, and a second run changes nothing."""
        Attachment = get_model("Attachment")
        b64 = base64.b64encode(b"%PDF-1.4 legacy").decode()
        legacy = await Attachment.create_from_file(
            b64, "legacy.pdf", model="Lesson", record=999999101, field="document", is_public=True)
        cover = await Attachment.create_from_file(
            b64, "cover.png", model="Course", record=999999102, field="image", is_public=True)

        await make_lesson_documents_private(self.env)
        await make_lesson_documents_private(self.env)  # idempotent

        rows = {r["id"]: r["is_public"] for r in await self.env.conn.fetch(
            "SELECT id, is_public FROM attachment WHERE id = ANY($1::int[])", [legacy, cover])}
        self.assertFalse(rows[legacy])
        self.assertTrue(rows[cover], "a course cover image (meant to be public) was changed")
