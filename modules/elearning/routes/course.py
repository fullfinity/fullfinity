# SPDX-License-Identifier: Apache-2.0
"""CourseControllerWebsite — public course catalog, course detail and the lesson
viewer, rendered inside the website's theme/chrome (mirrors the blog controller).

Learner identity comes from the portal login (``env.user.contact``). Gating is
enforced server-side: an Enrolled-only course serves a locked lesson only to an
enrolled learner (or as a free preview). Progress is recorded through the same
models the backend uses — a Web-Page/PDF lesson via an explicit "mark complete",
a Video via watch-progress from the LessonVideoPlayer island, a Quiz via the
surveys engine (the survey-completion bridge advances the enrollment).
"""

import os

from fastapi import Request, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import client_ip, env_ctx, get_model, UserError
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.env import Env
from fullfinity.engine.models import elevate
from fullfinity.engine.translation import t
from fullfinity.engine.utils import build_file_url
from fullfinity.engine.jinja_filters import install_translation_global, template_bytecode_cache
from fullfinity.engine.page_toast import redirect_with_toast

from ..models._helpers import video_embed_url


_current_dir = os.path.dirname(os.path.abspath(__file__))
_template_dir = os.path.join(_current_dir, "..", "templates")
elearning_jinja_env = install_translation_global(
    Environment(
        loader=FileSystemLoader(_template_dir),
        bytecode_cache=template_bytecode_cache(),
        # Visitors write into these pages (comments, names), so everything is escaped unless
        # a template marks it safe on purpose (`|safe` on server-built HTML, `|tojson` props).
        # `select_autoescape()` would NOT cover them: it keys on .html/.xml, not .jinja.
        autoescape=True,
    )
)


class CourseControllerWebsite(Controller):
    __inherit__ = "web"

    # ------------------------------------------------------------------ routes
    @route("/courses", methods=["GET"], auth="public")
    async def course_catalog(self, request: Request):
        return await self._render_catalog(request)

    @route("/courses/category/{category_slug}", methods=["GET"], auth="public")
    async def course_catalog_category(self, request: Request, category_slug: str):
        return await self._render_catalog(request, category_slug=category_slug)

    @route("/courses/{course_slug}/enroll", methods=["POST"], auth="public")
    async def course_enroll(self, request: Request, course_slug: str):
        db_result = await self._handle_database_selection(request, f"courses/{course_slug}/enroll")
        if db_result is not None:
            return db_result
        with elevate():
            course = await self._get_course(course_slug)
            contact = await self._elearning_current_contact()
            if contact is None:
                return RedirectResponse(url=f"/login?next=/courses/{course_slug}", status_code=303)
            # Invite-only, sold or closed courses are refused here, not merely hidden on
            # the page: this endpoint is reachable by a crafted POST.
            if await self._get_enrollment(course.id, contact) is None:
                refusal = await course.self_enrollment_refusal()
                if refusal:
                    raise HTTPException(status_code=403, detail=refusal["message"])
            await self._ensure_enrollment(course, contact, source="Self")
        return RedirectResponse(url=f"/courses/{course_slug}", status_code=303)

    @route("/courses/lesson/{lesson_id}/complete", methods=["POST"], auth="public")
    async def lesson_complete(self, request: Request, lesson_id: int):
        """Mark a lesson the learner completes by reading it (``Lesson.learner_may_mark_complete``)."""
        with elevate():
            contact = await self._elearning_current_contact()
            if contact is None:
                return JSONResponse({"ok": False, "error": "not_authenticated"}, status_code=401)
            lesson = await get_model("Lesson").filter(id=lesson_id).first()
            if not lesson:
                raise HTTPException(status_code=404, detail="Lesson not found")
            # A quiz completes only by passing it, a video only by watching it.
            if not lesson.learner_may_mark_complete():
                return JSONResponse({"ok": False, "error": "not_self_completable"}, status_code=403)
            enrollment = await self._get_enrollment(lesson.course_id, contact)
            if enrollment is None:
                return JSONResponse({"ok": False, "error": "not_enrolled"}, status_code=403)
            progress = await self._ensure_progress(enrollment, lesson)
            await progress.mark_complete()
        return JSONResponse({"ok": True})

    @route("/courses/lesson/{lesson_id}/progress", methods=["POST"], auth="public")
    async def lesson_progress(self, request: Request, lesson_id: int):
        """Record video watch-progress; auto-complete once ~95% is watched."""
        with elevate():
            contact = await self._elearning_current_contact()
            if contact is None:
                return JSONResponse({"ok": False, "error": "not_authenticated"}, status_code=401)
            lesson = await get_model("Lesson").filter(id=lesson_id).first()
            if not lesson:
                raise HTTPException(status_code=404, detail="Lesson not found")
            # Only a lesson the player tracks reports progress — never a quiz (its pass is
            # the only thing that completes it) or a page the learner marks done.
            if not lesson.reports_watch_progress():
                return JSONResponse({"ok": False, "error": "no_progress_tracking"}, status_code=403)
            enrollment = await self._get_enrollment(lesson.course_id, contact)
            if enrollment is None:
                return JSONResponse({"ok": False, "error": "not_enrolled"}, status_code=403)

            payload = await request.json()
            seconds = int(payload.get("seconds") or 0)
            pct = float(payload.get("pct") or 0.0)
            progress = await self._ensure_progress(enrollment, lesson)
            vals = {"watch_seconds": max(seconds, progress.watch_seconds),
                    "watch_pct": max(pct, progress.watch_pct)}
            if progress.state == "Not Started":
                vals["state"] = "In Progress"
            await progress.update(**vals)
            completed = False
            if pct >= 95.0 and progress.state != "Completed":
                await progress.mark_complete()
                completed = True
        return JSONResponse({"ok": True, "completed": completed})

    @route("/courses/{course_slug}/{lesson_slug}/comment", methods=["POST"], auth="public")
    async def lesson_comment(self, request: Request, course_slug: str, lesson_slug: str):
        db_result = await self._handle_database_selection(request, f"courses/{course_slug}/{lesson_slug}")
        if db_result is not None:
            return db_result
        form = await request.form()
        with elevate():
            enabled = await get_model("Configuration").get_config("elearning_enable_discussion")
            if enabled is not None and not enabled:
                raise HTTPException(status_code=403, detail="Discussion is disabled.")
            course = await self._get_course(course_slug)
            lesson = await get_model("Lesson").filter(course=course.id, slug=lesson_slug).first()
            if not lesson:
                raise HTTPException(status_code=404, detail="Lesson not found")
            # The signed-in learner IS the author — a name/email in the form is ignored —
            # and a guest or a non-enrolled learner on a gated course is refused by submit().
            contact = await self._elearning_current_contact()
            try:
                comment = await get_model("CourseComment").submit(
                    lesson=lesson, student=contact, content=form.get("content", ""),
                )
                # Say which happened: with moderation on, the comment is NOT posted yet.
                if comment.status == "Pending":
                    message, kind = t("Thanks! Your comment will appear once a moderator approves it."), "success"
                else:
                    message, kind = t("Your comment was posted."), "success"
            except UserError as error:
                message, kind = str(error), "error"
        return redirect_with_toast(f"/courses/{course_slug}/{lesson_slug}#discussion", message, kind)

    @route("/courses/{course_slug}", methods=["GET"], auth="public")
    async def course_detail(self, request: Request, course_slug: str):
        return await self._render_course(request, course_slug)

    # Registered before the lesson route: `/courses/<course>/<slug>` would otherwise take it as a
    # lesson. Lesson slugs cannot take these names (`RESERVED_LESSON_SLUGS`).
    @route("/courses/{course_slug}/final-exam", methods=["GET"], auth="public")
    async def course_final_exam(self, request: Request, course_slug: str):
        return await self._render_exam(request, course_slug)

    @route("/courses/{course_slug}/start", methods=["POST"], auth="public")
    async def course_start_attempt(self, request: Request, course_slug: str):
        """Start an attempt at the course's final exam or one of its quizzes.

        A POST of its own, never a side effect of opening a page: starting an attempt spends one,
        and the clock (if the exam has one) runs from here.
        """
        db_result = await self._handle_database_selection(request, f"courses/{course_slug}/start")
        if db_result is not None:
            return db_result
        self._preview_mode = False
        form = await request.form()
        try:
            survey_id = int(form.get("survey") or 0)
        except ValueError:
            survey_id = 0
        with elevate():
            course = await self._get_course(course_slug)
            contact = await self._elearning_current_contact()
            survey, back = await self._course_attempt_target(course, survey_id)
            if contact is None:
                return RedirectResponse(url=f"/login?next={back}", status_code=303)
            try:
                await survey.start_sitting(respondent=contact, ip_address=client_ip(request))
            except UserError as error:
                return redirect_with_toast(back, str(error), "error")
        return RedirectResponse(url=back, status_code=303)

    @route("/courses/{course_slug}/{lesson_slug}", methods=["GET"], auth="public")
    async def lesson_detail(self, request: Request, course_slug: str, lesson_slug: str):
        return await self._render_lesson(request, course_slug, lesson_slug)

    @route("/verify/{token}", methods=["GET"], auth="public")
    async def certificate_verify(self, request: Request, token: str):
        """The address every course certificate prints under "Verify at" — whoever holds the
        PDF can check it is genuine and still valid. It was printed on every certificate with
        nothing behind it."""
        return await self._render_verification(request, token)

    async def collect_content_sitemap_urls(self, website, base):
        """Contribute the catalog + published-course URLs to the website sitemap.

        Courses are site-wide (not per-website), so they're included for any site.
        A controller can be composed into the `web` MRO on a DB where its own
        module isn't installed, so guard on the model being present in this DB."""
        urls = await super().collect_content_sitemap_urls(website, base)
        env = env_ctx.get()
        if "Course" not in Env._model_caches.get(env.db_name, {}):
            return urls
        published = await get_model("Course").filter(state__eq="Published").all()
        if published:
            urls.append((f"{base}/courses", None))
        for course in published:
            if course.slug:
                urls.append((f"{base}/courses/{course.slug.strip('/')}", course.updated_date))
        return urls

    # ------------------------------------------------------------------ helpers
    async def _is_authenticated(self):
        """True for a real logged-in user (internal or portal) — NOT the guest.

        The public-page guest fallback is a real User (id 2) with its own Contact,
        so 'logged in' must key on group membership, not env.user being set."""
        env = env_ctx.get()
        if not env or not env.user or not env.user.id:
            return False
        groups = list((env.user_data or {}).get("group_names", []))
        if not groups:
            await env.user.fetch_related("groups")
            groups = [g.identifier for g in (env.user.groups or [])]
        return "core_internal" in groups or "core_portal" in groups

    async def _elearning_current_contact(self):
        """The learner Contact for the current authenticated user (None for guest)."""
        if not await self._is_authenticated():
            return None
        env = env_ctx.get()
        await env.user.fetch_related("contact")
        return env.user.contact

    async def _get_course(self, slug, allow_unpublished=False):
        Course = get_model("Course")
        q = Course.filter(slug=slug)
        course = await q.prefetch_related("category").first()
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")
        if course.state != "Published" and not allow_unpublished and not self._preview_mode:
            raise HTTPException(status_code=404, detail="Course not found")
        return course

    async def _get_enrollment(self, course_id, contact):
        if contact is None:
            return None
        return await get_model("Enrollment").filter(course=course_id, student=contact.id).first()

    async def _ensure_enrollment(self, course, contact, source="Self"):
        enrollment = await self._get_enrollment(course.id, contact)
        if enrollment:
            return enrollment
        await contact.fetch_related("parent")
        return (await get_model("Enrollment").create([{
            "course": course.id, "student": contact.id, "source": source,
            "partner_org": (contact.parent.id if contact.parent else None),
        }]))[0]

    async def _course_attempt_target(self, course, survey_id):
        """(survey, page to return to) for an attempt at this course — its final exam, or a
        quiz lesson of it. Anything else is not this course's to start."""
        if survey_id and survey_id == course.final_exam_id:
            survey = await get_model("Survey").filter(id=survey_id).first()
            return survey, f"/courses/{course.slug}/final-exam"
        lesson = await get_model("Lesson").filter(
            course=course.id, quiz=survey_id, content_type="Quiz").first() if survey_id else None
        if not lesson:
            raise HTTPException(status_code=404, detail="Not found")
        return await get_model("Survey").filter(id=survey_id).first(), f"/courses/{course.slug}/{lesson.slug}"

    async def _attempt_panel(self, survey, course, contact, enrollment, submit_base):
        """What a quiz or exam shows a learner: the questions of the attempt they are in, or the
        rules and a Start button (or why they cannot start)."""
        if contact is None or survey is None:
            return None, None
        if not await survey.needs_sitting():
            config = await survey.to_public_config(
                submit_url=f"/survey/s/{submit_base}/submit",
                autosave_url=f"/survey/s/{submit_base}/save",
                is_open=(survey.state == "Open"),
            )
            return config, None
        sitting = await survey.running_sitting(respondent=contact) if survey.state == "Open" else None
        if sitting is not None:
            config = await survey.to_public_config(
                submit_url=f"/survey/s/{submit_base}/submit",
                autosave_url=f"/survey/s/{submit_base}/save",
                is_open=True, sitting=sitting,
            )
            return config, None
        used = len(await enrollment.attempts_at(survey, course)) if enrollment else 0
        refusal = (t("This is not open yet.") if survey.state != "Open"
                   else await survey._sitting_refusal(contact))
        return None, {
            "survey": survey,
            "refusal": refusal,
            "attempts_used": used,
            "max_attempts": course.max_attempts,
            "question_count": survey.question_count,
            "time_limit": survey.time_limit,
            "passing_score": survey.passing_score,
        }

    async def _ensure_progress(self, enrollment, lesson):
        LessonProgress = get_model("LessonProgress")
        progress = await LessonProgress.filter(enrollment=enrollment.id, lesson=lesson.id).first()
        if progress is None:
            progress = (await LessonProgress.create([{
                "enrollment": enrollment.id, "lesson": lesson.id,
            }]))[0]
        return progress

    async def _course_outline(self, course):
        """An ordered [{section, lessons:[...]}] outline for a course."""
        Section = get_model("CourseSection")
        Lesson = get_model("Lesson")
        sections = await Section.filter(course=course.id).order_by("sequence ASC", "id ASC").all()
        lessons = await Lesson.filter(course=course.id).order_by("sequence ASC", "id ASC").all()
        by_section = {}
        for lesson in lessons:
            by_section.setdefault(lesson.section_id, []).append(lesson)
        return [{"section": s, "lessons": by_section.get(s.id, [])} for s in sections]

    # ------------------------------------------------------------------ renders
    async def _render_catalog(self, request: Request, category_slug: str = None):
        self._current_request = request
        # Preview relaxes publication AND enrollment gating, so it is granted to whoever
        # edits the site, never to whoever appends `?preview=1` (that bypassed every
        # Enrolled-only / Invite-only course and every unpublished one).
        self._preview_mode = False
        await self._load_preview_state(request)
        path = f"courses/category/{category_slug}" if category_slug else "courses"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            Course = get_model("Course")
            CourseCategory = get_model("CourseCategory")
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            query = Course.filter(state="Published")
            category = None
            if category_slug:
                category = await CourseCategory.filter(slug=category_slug).first()
                if not category:
                    raise HTTPException(status_code=404, detail="Category not found")
                query = query.filter(category__id__eq=category.id)
            courses = await query.prefetch_related("category").order_by("created_date DESC").all()
            categories = await CourseCategory.filter().order_by("sequence ASC").all()

            # The listing's own title and meta description are our copy, not course data,
            # so they go through t() — the page is served in the visitor's language and
            # the meta description is what search results show.
            mock_page = self._create_dynamic_page(
                website=website, name=(category.name if category else t("Courses")),
                section=t("Courses") if category else None,
                meta_description=t("Browse our courses and certifications"),
            )
            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)
            render_context.update({
                "courses": courses, "categories": categories, "current_category": category,
            })

            template = elearning_jinja_env.get_template("courses_list.jinja")
            content = template.render(**render_context)
            html = await self._render_page(mock_page, [content], render_context)
            return await self._build_response(request, html, request_context)

    async def _render_course(self, request: Request, course_slug: str):
        self._current_request = request
        # Preview relaxes publication AND enrollment gating, so it is granted to whoever
        # edits the site, never to whoever appends `?preview=1` (that bypassed every
        # Enrolled-only / Invite-only course and every unpublished one).
        self._preview_mode = False
        await self._load_preview_state(request)
        path = f"courses/{course_slug}"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            course = await self._get_course(course_slug)
            contact = await self._elearning_current_contact()
            enrollment = await self._get_enrollment(course.id, contact)
            outline = await self._course_outline(course)
            completed_ids = set()
            if enrollment:
                await enrollment.fetch_related("lesson_progress")
                completed_ids = {p.lesson_id for p in (enrollment.lesson_progress or []) if p.state == "Completed"}

            enroll_refusal = None if enrollment else await course.self_enrollment_refusal()
            mock_page = self._create_dynamic_page(
                website=website, name=course.title,
                meta_description=course.subtitle or course.description,
            )
            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)
            render_context.update({
                "course": course, "outline": outline, "enrollment": enrollment,
                "is_enrolled": enrollment is not None, "completed_ids": completed_ids,
                "logged_in": render_context.get("is_authenticated", False),
                "enroll_refusal": enroll_refusal,
            })

            template = elearning_jinja_env.get_template("course_detail.jinja")
            content = template.render(**render_context)
            html = await self._render_page(mock_page, [content], render_context)
            return await self._build_response(request, html, request_context)

    async def _render_exam(self, request: Request, course_slug: str):
        self._current_request = request
        self._preview_mode = False
        path = f"courses/{course_slug}/final-exam"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            course = await self._get_course(course_slug)
            if not course.final_exam_id:
                raise HTTPException(status_code=404, detail="Not found")
            contact = await self._elearning_current_contact()
            if contact is None:
                return RedirectResponse(url=f"/login?next=/{path}", status_code=303)
            enrollment = await self._get_enrollment(course.id, contact)
            if enrollment is None:
                return redirect_with_toast(
                    f"/courses/{course_slug}", t("Enroll in the course to take its exam."), "info")
            exam = await get_model("Survey").filter(id=course.final_exam_id).first()
            exam_config, exam_start = await self._attempt_panel(
                exam, course, contact, enrollment, exam.public_token)

            mock_page = self._create_dynamic_page(
                website=website, name=exam.title, section=course.title,
                meta_description=course.subtitle,
            )
            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)
            render_context.update({
                "course": course, "enrollment": enrollment, "exam": exam,
                "exam_config": exam_config, "exam_start": exam_start,
            })
            template = elearning_jinja_env.get_template("course_exam.jinja")
            content = template.render(**render_context)
            html = await self._render_page(mock_page, [content], render_context)
            return await self._build_response(request, html, request_context)

    async def _render_verification(self, request: Request, token: str):
        self._current_request = request
        self._preview_mode = False
        path = f"verify/{token}"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            enrollment = None
            if token:
                enrollment = await get_model("Enrollment").filter(
                    public_token=token, state__in=["Certified", "Expired"],
                ).prefetch_related("course", "student").first()
            mock_page = self._create_dynamic_page(
                website=website, name=t("Certificate Verification"), meta_description=None,
            )
            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)
            render_context.update({"enrollment": enrollment, **(
                await enrollment.report_certificate_data() if enrollment else {})})
            template = elearning_jinja_env.get_template("certificate_verify.jinja")
            content = template.render(**render_context)
            html = await self._render_page(mock_page, [content], render_context)
            return await self._build_response(request, html, request_context)

    async def _render_lesson(self, request: Request, course_slug: str, lesson_slug: str):
        self._current_request = request
        # Preview relaxes publication AND enrollment gating, so it is granted to whoever
        # edits the site, never to whoever appends `?preview=1` (that bypassed every
        # Enrolled-only / Invite-only course and every unpublished one).
        self._preview_mode = False
        await self._load_preview_state(request)
        path = f"courses/{course_slug}/{lesson_slug}"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            course = await self._get_course(course_slug)
            lesson = await get_model("Lesson").filter(course=course.id, slug=lesson_slug).first()
            if not lesson:
                raise HTTPException(status_code=404, detail="Lesson not found")

            contact = await self._elearning_current_contact()
            enrollment = await self._get_enrollment(course.id, contact)

            # Gating: an Enrolled/Invite-only course serves a locked lesson only to
            # an enrolled learner — otherwise a free-preview lesson, or a redirect.
            gated = course.access_mode in ("Enrolled only", "Invite only")
            if gated and enrollment is None and not lesson.is_preview and not self._preview_mode:
                return RedirectResponse(url=f"/courses/{course_slug}", status_code=303)

            outline = await self._course_outline(course)
            progress = None
            completed_ids = set()
            if enrollment:
                progress = await self._ensure_progress(enrollment, lesson)
                await enrollment.fetch_related("lesson_progress")
                completed_ids = {p.lesson_id for p in (enrollment.lesson_progress or []) if p.state == "Completed"}

            # Content by type.
            # Built up-front: a Web-Page lesson renders website sections below, and a
            # section template resolves {{ t('…') }} out of the render context. Building
            # it after the blocks left them with an empty context, so any section with a
            # translated string died with "'t' is undefined".
            mock_page = self._create_dynamic_page(
                website=website, name=lesson.title, section=course.title,
                meta_description=course.subtitle,
            )
            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            lesson_html = ""
            video_props = None
            quiz = None
            if lesson.content_type == "Web Page":
                sections = await (
                    get_model("WebPageLayout").filter(lesson__id__eq=lesson.id)
                    .prefetch_related("block").order_by("order ASC").all()
                )
                rendered = await self._render_blocks(sections, render_context) if sections else []
                lesson_html = "\n".join(rendered)
            elif lesson.content_type == "Video":
                video_props = {
                    "lesson_id": lesson.id,
                    "embed_url": video_embed_url(lesson.video_url, lesson.video_provider),
                    "resume_seconds": (progress.watch_seconds if progress else 0),
                    "progress_url": f"/courses/lesson/{lesson.id}/progress",
                    "can_track": enrollment is not None,
                }
            quiz_config = None
            quiz_start = None
            if lesson.content_type == "Quiz" and lesson.quiz_id:
                quiz = await get_model("Survey").filter(id=lesson.quiz_id).first()
                # Embed the quiz inline (SurveyTaker island) rather than linking to
                # the standalone survey take page — that page's "Logged-in users"
                # gate would bounce the learner to /login even when authenticated.
                # The island posts straight to the submit endpoint, which resolves
                # the logged-in learner as the respondent.
                if quiz:
                    quiz_config, quiz_start = await self._attempt_panel(
                        quiz, course, contact, enrollment, quiz.public_token)

            # Prev/next within the flattened lesson order.
            flat = [l for grp in outline for l in grp["lessons"]]
            idx = next((i for i, l in enumerate(flat) if l.id == lesson.id), None)
            prev_lesson = flat[idx - 1] if idx not in (None, 0) else None
            next_lesson = flat[idx + 1] if idx is not None and idx + 1 < len(flat) else None

            discussion_enabled = await get_model("Configuration").get_config("elearning_enable_discussion")
            discussion_enabled = True if discussion_enabled is None else bool(discussion_enabled)
            comments = []
            comment_refusal = None
            if discussion_enabled:
                comment_refusal = await get_model("CourseComment").comment_refusal(lesson, contact)
                comments = await (
                    get_model("CourseComment").filter(lesson__id__eq=lesson.id, status="Approved")
                    .order_by("created_date ASC").all()
                )

            render_context.update({
                "course": course, "lesson": lesson, "outline": outline,
                # Signed here, after the access check above: the attachment is private.
                "document_url": build_file_url(lesson.document) if lesson.document else None,
                "lesson_html": lesson_html, "video_props": video_props, "quiz": quiz,
                "quiz_config": quiz_config, "quiz_start": quiz_start,
                "enrollment": enrollment, "is_enrolled": enrollment is not None,
                "completed_ids": completed_ids, "is_completed": lesson.id in completed_ids,
                "can_mark_complete": lesson.learner_may_mark_complete(),
                "logged_in": render_context.get("is_authenticated", False),
                "prev_lesson": prev_lesson, "next_lesson": next_lesson,
                "comments": comments,
                "discussion_enabled": discussion_enabled,
                "comment_refusal": comment_refusal,
            })

            # Internal-user toolbar → page builder for Web-Page lessons.
            if render_context.get("is_internal_user") and lesson.content_type == "Web Page":
                render_context["toolbar_data"] = {
                    **render_context.get("toolbar_data", {}),
                    "pageType": "lesson", "pageId": lesson.id,
                    "editUrl": f"/app/website/page-builder/lesson/{lesson.id}",
                }

            template = elearning_jinja_env.get_template("lesson.jinja")
            content = template.render(**render_context)
            html = await self._render_page(mock_page, [content], render_context)
            return await self._build_response(request, html, request_context)
