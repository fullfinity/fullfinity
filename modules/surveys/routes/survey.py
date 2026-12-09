# SPDX-License-Identifier: Apache-2.0
"""Public survey-taking surface — server-rendered on the website-independent
public shell (``__inherit__ = "web"``), interactive via the ``SurveyTaker`` island.

Three entry points, one engine:
- ``/survey/s/{public_token}``    — the open link (anonymous, or logged-in mode).
- ``/survey/{token}``             — a personal invitation (identifies the respondent).
- ``/survey/test/{public_token}`` — a test run, for whoever builds surveys (counted nowhere;
  see ``SurveyResponse.is_test``).
- the matching ``/submit`` + ``/save`` + ``/upload`` POST routes.

Every read/write runs under ``elevate()`` because the visitor is anonymous. The
server never trusts the client for branching or required-ness — it re-loads the
survey and re-validates in ``Survey.record_response``.

Access is decided ONCE per entry point and applied to every route under it: the
open link's page, submit, autosave and upload all go through
``_survey_open_access`` (so "Invited only" and "Logged-in users" hold on the POSTs
too, not only on the page that renders the form), and the invitation routes all
validate the invite token. A file upload therefore needs the same link the form
does, and is filed against that survey — ``record_response`` accepts a file answer
only if it references an upload made for that survey.
"""

import base64
import logging
import os

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import elevate, env_ctx, get_model, t, AccessError, UserError
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.jinja_filters import install_translation_global
from fullfinity.engine.base import client_ip

logger = logging.getLogger(__name__)

_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
_env = install_translation_global(
    Environment(loader=FileSystemLoader(_template_dir), autoescape=True)
)

# A file answer's ceiling, and the multipart framing allowed on top of it. The body is refused
# from its declared length before anything is parsed, and the file is then read in chunks that
# stop at the cap — it is never pulled into memory whole on the say-so of the client.
_UPLOAD_MAX_BYTES = 25 * 1024 * 1024
_UPLOAD_FRAMING_BYTES = 64 * 1024
_UPLOAD_CHUNK = 1024 * 1024
# Uploads one client may make per window. A respondent attaches a file or two; past this it is a
# script filling the filestore.
_UPLOADS_PER_IP = 30
_UPLOAD_WINDOW_SECONDS = 3600


async def _over_limit(key: str, limit: int, window: int) -> bool:
    """Count one hit on `key` in a fixed window; True once the window holds more than `limit`.

    Fails CLOSED: if the counter cannot be read, the upload is refused rather than let through
    unmetered — an anonymous write to the filestore is exactly what this limits.
    """
    try:
        store = env_ctx.get().valstore("surveys")
        return await store.hit(key, limit, window)
    except Exception:
        logger.exception("surveys: rate-limit store unavailable; refusing the upload")
        return True



class SurveyController(Controller):
    __inherit__ = "web"

    # --------------------------------------------------------------- shell
    async def _survey_shell(self, request: Request, path: str, name: str):
        self._current_request = request
        self._preview_mode = False
        self._draft_settings = None
        self._preview_theme_module_id = None
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result, None, None
        page = self._create_dynamic_page(name, meta_description=t("Take the survey."))
        request_context = await self._get_request_context(request, path)
        render_context = await self._build_render_context(page, [], request_context)
        return page, request_context, render_context

    async def _survey_render(self, request, template_name, page, request_context, render_context, **extra):
        render_context.update(extra)
        content = _env.get_template(template_name).render(**render_context)
        html = await self._render_page(page, [content], render_context)
        return await self._build_response(request, html, request_context)

    async def _survey_by_public(self, public_token):
        return await get_model("Survey").filter(public_token=public_token).first()

    async def _survey_visitor_signed_in(self) -> bool:
        """Whether the visitor holds an account — staff or portal — rather than being a guest."""
        group_names = await self._group_names()
        return "core_internal" in group_names or "core_portal" in group_names

    async def _survey_open_access(self, survey):
        """Who may use a survey's OPEN link — the one answer every open-link route applies.

        Returns None when the visitor may proceed, ``"invalid"`` when the link does not open
        this survey to anyone (no such survey, or it is invitation-only), and ``"login"`` when
        it is for signed-in users and the visitor is a guest. The page used to be the only route
        that asked: submit ignored "Logged-in users" and autosave did not refuse "Invited only",
        so the restriction held for a browser and for nobody posting directly.
        """
        if not survey or survey.access_mode == "Invited only":
            return "invalid"
        if survey.access_mode == "Logged-in users" and not await self._survey_visitor_signed_in():
            return "login"
        return None

    async def _survey_open_or_refuse(self, public_token):
        """The open-link survey for a POST route, or AccessError — same rule as the page."""
        survey = await self._survey_by_public(public_token)
        denied = await self._survey_open_access(survey)
        if denied == "login":
            raise AccessError(t("Sign in to take this survey."))
        if denied:
            raise AccessError(t("This survey link is invalid."))
        return survey

    async def _survey_may_test(self) -> bool:
        """Whether the visitor builds surveys, and so may take one as a test run."""
        return "survey_user_group" in await self._group_names()

    async def _survey_tester(self):
        """The signed-in survey builder's Contact — who a test run is filed under."""
        env = env_ctx.get()
        await env.user.fetch_related("contact")
        return env.user.contact

    async def _survey_test_or_refuse(self, public_token):
        """The survey for a test-run POST route, or AccessError — same rule as its page."""
        if not await self._survey_may_test():
            raise AccessError(t("Only people who build surveys can test one."))
        survey = await self._survey_by_public(public_token)
        if not survey:
            raise AccessError(t("This survey link is invalid."))
        return survey

    # --------------------------------------------------------------- open link
    @route("/survey/s/{public_token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def survey_take_open(self, request: Request, public_token: str):
        page, rc, ctx = await self._survey_shell(request, f"survey/s/{public_token}", "Survey")
        if rc is None:
            return page
        with elevate():
            survey = await self._survey_by_public(public_token)
            denied = await self._survey_open_access(survey)
        if denied == "invalid":
            return await self._survey_render(request, "survey_invalid.jinja", page, rc, ctx)
        if denied == "login":
            return RedirectResponse(f"/login?next=/survey/s/{public_token}", status_code=303)
        with elevate():
            try:
                sitting = await self._survey_sitting(
                    request, survey, respondent=await self._survey_logged_in_contact(survey))
            except UserError as exc:
                # Whoever builds surveys is offered the way past the refusal that counts nothing.
                test_url = (f"/survey/test/{public_token}"
                            if await self._survey_may_test() else None)
                return await self._survey_render(
                    request, "survey_invalid.jinja", page, rc, ctx, message=str(exc),
                    test_url=test_url)
            config = await survey.to_public_config(
                submit_url=f"/survey/s/{public_token}/submit",
                autosave_url=f"/survey/s/{public_token}/save",
                is_open=(survey.state == "Open"),
                sitting=sitting,
            )
        return await self._survey_render(
            request, "survey_take.jinja", page, rc, ctx,
            survey_title=survey.title, survey_config=config,
        )

    @route("/survey/s/{public_token}/submit", methods=["POST"], auth="public")
    async def survey_submit_open(self, request: Request, public_token: str):
        body = await request.json()
        with elevate():
            survey = await self._survey_open_or_refuse(public_token)
            result = await self._survey_do_submit(request, survey, body, invite=None)
        return JSONResponse(result)

    @route("/survey/s/{public_token}/save", methods=["POST"], auth="public")
    async def survey_save_open(self, request: Request, public_token: str):
        body = await request.json()
        with elevate():
            survey = await self._survey_open_or_refuse(public_token)
            respondent = await self._survey_logged_in_contact(survey)
            resp = await survey.save_partial(
                body.get("answers"), respondent=respondent,
                response_token=body.get("resume_token"), ip_address=client_ip(request),
            )
        return JSONResponse({"resume_token": resp.response_token if resp else None})

    # --------------------------------------------------------------- test run
    @route("/survey/test/{public_token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def survey_take_test(self, request: Request, public_token: str):
        """Take a survey as a test run — in any state, past its access mode and every module's
        attempt rules, graded and counted nowhere. Signed-out visitors sign in first."""
        page, rc, ctx = await self._survey_shell(request, f"survey/test/{public_token}", "Survey")
        if rc is None:
            return page
        env = env_ctx.get()
        if not (env and env.user and env.user.id):
            return RedirectResponse(f"/login?next=/survey/test/{public_token}", status_code=303)
        if not await self._survey_may_test():
            return await self._survey_render(request, "survey_invalid.jinja", page, rc, ctx)
        with elevate():
            survey = await self._survey_by_public(public_token)
            if not survey:
                return await self._survey_render(request, "survey_invalid.jinja", page, rc, ctx)
            tester = await self._survey_tester()
            await survey.discard_finished_test_runs(tester)
            sitting = None
            if await survey.needs_sitting():
                sitting = await survey.start_sitting(respondent=tester, test=True)
            config = await survey.to_public_config(
                submit_url=f"/survey/test/{public_token}/submit",
                autosave_url=f"/survey/test/{public_token}/save",
                is_open=True,
                respondent_name=tester.name if tester else None,
                sitting=sitting,
            )
        return await self._survey_render(
            request, "survey_take.jinja", page, rc, ctx,
            survey_title=survey.title, survey_config=config, test_run=True,
        )

    @route("/survey/test/{public_token}/submit", methods=["POST"], auth="public")
    async def survey_submit_test(self, request: Request, public_token: str):
        body = await request.json()
        with elevate():
            survey = await self._survey_test_or_refuse(public_token)
            result = await self._survey_do_submit(request, survey, body, invite=None, test=True)
        return JSONResponse(result)

    @route("/survey/test/{public_token}/save", methods=["POST"], auth="public")
    async def survey_save_test(self, request: Request, public_token: str):
        body = await request.json()
        with elevate():
            survey = await self._survey_test_or_refuse(public_token)
            resp = await survey.save_partial(
                body.get("answers"), respondent=await self._survey_tester(),
                response_token=body.get("resume_token"), test=True,
            )
        return JSONResponse({"resume_token": resp.response_token if resp else None})

    @route("/survey/test/{public_token}/upload", methods=["POST"], auth="public")
    async def survey_upload_test(self, request: Request, public_token: str):
        """A file answer for a test run."""
        with elevate():
            survey = await self._survey_test_or_refuse(public_token)
            return JSONResponse(await self._survey_store_upload(request, survey, test=True))

    # --------------------------------------------------------------- invitation
    @route("/survey/{token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def survey_take_invited(self, request: Request, token: str):
        page, rc, ctx = await self._survey_shell(request, f"survey/{token}", "Survey")
        if rc is None:
            return page
        with elevate():
            invite = await get_model("SurveyInvite").validate_token(token)
            if not invite:
                return await self._survey_render(request, "survey_invalid.jinja", page, rc, ctx)
            await invite.mark_opened()
            await invite.fetch_related("survey", "contact")
            survey = invite.survey
            try:
                sitting = await self._survey_sitting(
                    request, survey, respondent=invite.contact, invite=invite, email=invite.email)
            except UserError as exc:
                return await self._survey_render(
                    request, "survey_invalid.jinja", page, rc, ctx, message=str(exc))
            config = await survey.to_public_config(
                submit_url=f"/survey/{token}/submit",
                autosave_url=f"/survey/{token}/save",
                is_open=(survey.state == "Open"),
                respondent_name=(invite.contact.name if invite.contact else invite.email),
                sitting=sitting,
            )
        return await self._survey_render(
            request, "survey_take.jinja", page, rc, ctx,
            survey_title=survey.title, survey_config=config,
        )

    @route("/survey/{token}/submit", methods=["POST"], auth="public")
    async def survey_submit_invited(self, request: Request, token: str):
        body = await request.json()
        with elevate():
            invite = await get_model("SurveyInvite").validate_token(token)
            if not invite:
                raise AccessError("This invitation is invalid or has expired.")
            await invite.fetch_related("survey", "contact")
            result = await self._survey_do_submit(request, invite.survey, body, invite=invite)
        return JSONResponse(result)

    @route("/survey/{token}/save", methods=["POST"], auth="public")
    async def survey_save_invited(self, request: Request, token: str):
        body = await request.json()
        with elevate():
            invite = await get_model("SurveyInvite").validate_token(token)
            if not invite:
                raise AccessError("This invitation is invalid or has expired.")
            await invite.fetch_related("survey", "contact")
            resp = await invite.survey.save_partial(
                body.get("answers"), respondent=invite.contact, invite=invite,
                email=invite.email, response_token=body.get("resume_token"),
                ip_address=client_ip(request),
            )
        return JSONResponse({"resume_token": resp.response_token if resp else None})

    # --------------------------------------------------------------- file upload
    @route("/survey/s/{public_token}/upload", methods=["POST"], auth="public")
    async def survey_upload_open(self, request: Request, public_token: str):
        """A file answer for the open link — the same access rule as its submit."""
        with elevate():
            survey = await self._survey_open_or_refuse(public_token)
            return JSONResponse(await self._survey_store_upload(request, survey))

    @route("/survey/{token}/upload", methods=["POST"], auth="public")
    async def survey_upload_invited(self, request: Request, token: str):
        """A file answer for a personal invitation."""
        with elevate():
            invite = await get_model("SurveyInvite").validate_token(token)
            if not invite:
                raise AccessError(t("This invitation is invalid or has expired."))
            await invite.fetch_related("survey")
            return JSONResponse(await self._survey_store_upload(request, invite.survey))

    async def _survey_store_upload(self, request, survey, test=False) -> dict:
        """Store a file-answer upload as an Attachment filed against `survey`; return its id.

        The SurveyTaker posts the file here on selection; the returned id becomes the answer
        value, and ``Survey.record_response`` accepts it only because it is filed against this
        survey. Metered per client, refused from its declared size before parsing, and read in
        chunks that stop at the cap.
        """
        if survey.state != "Open" and not test:
            raise UserError(t("This survey is not currently accepting responses."))
        if await _over_limit(
            f"upload_ip:{client_ip(request) or ''}", _UPLOADS_PER_IP, _UPLOAD_WINDOW_SECONDS,
        ):
            raise UserError(t("Too many uploads. Please try again later."))
        declared = request.headers.get("content-length")
        if not declared or not declared.isdigit():
            raise UserError(t("The upload did not say how large it is. Please try again."))
        if int(declared) > _UPLOAD_MAX_BYTES + _UPLOAD_FRAMING_BYTES:
            raise UserError(t("File is too large (25 MB maximum)."))

        form = await request.form(max_files=1, max_fields=5)
        try:
            upload = form.get("file")
            if upload is None or isinstance(upload, str):
                raise UserError(t("No file was provided."))
            chunks, size = [], 0
            while True:
                chunk = await upload.read(_UPLOAD_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > _UPLOAD_MAX_BYTES:
                    raise UserError(t("File is too large (25 MB maximum)."))
                chunks.append(chunk)
            filename = upload.filename or "upload"
        finally:
            await form.close()
        # create_from_file base64-decodes its input and returns the new id. No `field`: that
        # would make each upload REPLACE the survey's previous one.
        attachment_id = await get_model("Attachment").create_from_file(
            base64.b64encode(b"".join(chunks)), filename,
            model="Survey", record=survey.id, is_public=False,
        )
        return {"id": attachment_id, "name": filename}

    # --------------------------------------------------------------- results
    @route("/survey/results/{token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def survey_results(self, request: Request, token: str):
        """Per-question results page. Internal staff always see it (the admin
        'Analyze Responses' button); anonymous visitors only when the survey is
        shared, and then with free-text answers redacted."""
        from fullfinity.engine.middleware import GROUP_INTERNAL, _get_user_group_identifiers

        page, rc, ctx = await self._survey_shell(request, f"survey/results/{token}", "Survey results")
        if rc is None:
            return page
        env = env_ctx.get()
        is_staff = False
        if env and env.user and env.user.id:
            try:
                is_staff = GROUP_INTERNAL in _get_user_group_identifiers(env.user.id)
            except Exception:
                is_staff = False
        with elevate():
            survey = await self._survey_by_public(token)
            if not survey or (not survey.results_shared and not is_staff):
                return await self._survey_render(request, "survey_invalid.jinja", page, rc, ctx)
            results = await survey.results_data(shared=not is_staff)
        return await self._survey_render(
            request, "survey_results.jinja", page, rc, ctx,
            survey_title=survey.title, results=results,
        )

    # --------------------------------------------------------------- certificate
    @route("/survey/certificate/{response_token}", methods=["GET"], auth="public")
    async def survey_certificate(self, request: Request, response_token: str):
        """Download the certificate PDF for a passed certification response. The
        report is store_copy=True, so this returns exactly what was issued."""
        from fastapi.responses import Response
        from fullfinity.engine.reports import generate_pdf_bytes

        with elevate():
            response = await get_model("SurveyResponse").filter(
                response_token=response_token,
            ).prefetch_related("survey").first()
            if not response or not response.is_passed or not response.certificate_id:
                raise AccessError("This certificate is not available.")
            survey = response.survey
            if not survey or not survey.certificate_report_id:
                raise AccessError("This certificate is not available.")
            # An anonymous download has nobody signed in, and renders as the survey's company.
            content, filename, _media_type = await generate_pdf_bytes(
                survey.certificate_report_id, model="SurveyResponse", instance_ids=[response.id],
                company_id=survey.company_id,
            )
        return Response(
            content, media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{filename}"'},
        )

    # --------------------------------------------------------------- shared
    async def _survey_sitting(self, request, survey, respondent=None, invite=None, email=None):
        """The respondent's sitting when the survey is timed or draws its questions, else None.

        Started when the page is served, so the clock runs from the moment the questions are
        visible. A preview (a survey not yet open) has no sitting: nothing it shows is saved.
        """
        if survey.state != "Open" or not await survey.needs_sitting():
            return None
        return await survey.start_sitting(
            respondent=respondent, invite=invite, email=email, ip_address=client_ip(request))

    async def _survey_logged_in_contact(self, survey):
        """The current user's Contact for a Logged-in-users survey, else None."""
        if survey.access_mode != "Logged-in users":
            return None
        env = env_ctx.get()
        user = env.user if env else None
        if not user or not user.id:
            return None
        await user.fetch_related("contact")
        return user.contact

    async def _survey_do_submit(self, request, survey, body, invite=None, test=False):
        if survey.state != "Open" and not test:
            raise UserError(t("This survey is not currently accepting responses."))
        answers = body.get("answers") or {}
        resume_token = body.get("resume_token")
        if test:
            respondent, email = await self._survey_tester(), None
        else:
            respondent = invite.contact if invite else await self._survey_logged_in_contact(survey)
            email = (invite.email if invite else None) or body.get("email")
        response = await survey.record_response(
            answers, respondent=respondent, invite=invite, email=email,
            response_token=resume_token, ip_address=client_ip(request), test=test,
        )
        result = {
            "ok": True,
            "thank_you": survey.thank_you_text or "Thank you for your response.",
            "is_quiz": survey.is_quiz,
        }
        if survey.is_quiz and survey.scoring_mode != "No scoring":
            result.update({
                "score": response.score,
                "score_percentage": response.score_percentage,
                "is_passed": response.is_passed,
            })
        if survey.is_certification and response.is_passed and response.certificate_id:
            result["certificate_url"] = f"/survey/certificate/{response.response_token}"
        return result
