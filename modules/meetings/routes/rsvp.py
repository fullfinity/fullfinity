# SPDX-License-Identifier: Apache-2.0
"""The attendee's answer page — reached from the Yes / Maybe / No buttons in an invitation.

Rendered on the website-independent public shell (``__inherit__ = "web"``), so it works
with only the Meetings app installed. The token in the address IS the attendee's access:
it names one attendee of one meeting and nothing else.

Opening the page never records an answer. Mail scanners and link previews open every link in
an email; if a GET answered, one scanner would accept AND decline for the attendee before
they had read the invitation. The button in the email pre-selects the answer; the attendee
confirms it on the page with a POST.
"""

import os

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import elevate, get_model, t
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.jinja_filters import install_translation_global

_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
_env = install_translation_global(
    Environment(loader=FileSystemLoader(_template_dir), autoescape=True)
)

_ANSWERS = ("Accepted", "Tentative", "Declined")


class MeetingRsvpController(Controller):
    __inherit__ = "web"

    async def _rsvp_page(self, request: Request, token: str, attendee, just_answered=False, preselect=None):
        path = f"meeting/rsvp/{token}"
        self._current_request = request
        self._preview_mode = False
        self._draft_settings = None
        self._preview_theme_module_id = None
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result
        page = self._create_dynamic_page(t("Meeting invitation"), seo_noindex=True)
        request_context = await self._get_request_context(request, path)
        render_context = await self._build_render_context(page, [], request_context)
        render_context.update({
            "rsvp": await self._view(attendee) if attendee else None,
            "action_url": f"/{path}",
            "just_answered": just_answered,
            "preselect": preselect if preselect in _ANSWERS else None,
        })
        content = _env.get_template("meeting_rsvp.jinja").render(**render_context)
        html = await self._render_page(page, [content], render_context)
        return await self._build_response(request, html, request_context)

    async def _view(self, attendee):
        meeting = attendee.meeting
        await meeting.fetch_related("organizer")
        return {
            "name": meeting.name,
            "when": await meeting.invitation_when(),
            "location": meeting.location or "",
            "meeting_link": meeting.meeting_link or "",
            "organizer": meeting.organizer.name if meeting.organizer else "",
            "attendee": attendee.contact.name if attendee.contact else "",
            "status": attendee.status or "Needs Action",
        }

    async def _attendee(self, token):
        return await get_model("FkMeetingAttendee").filter(rsvp_token=token).prefetch_related(
            "meeting", "contact",
        ).first() if token else None

    @route("/meeting/rsvp/{token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def meeting_rsvp(self, request: Request, token: str):
        with elevate():
            attendee = await self._attendee(token)
            return await self._rsvp_page(
                request, token, attendee, preselect=request.query_params.get("answer"),
            )

    @route("/meeting/rsvp/{token}", methods=["POST"], auth="public", response_class=HTMLResponse)
    async def meeting_rsvp_answer(self, request: Request, token: str):
        form = await request.form()
        answer = form.get("answer")
        with elevate():
            attendee = None
            if answer in _ANSWERS:
                await get_model("Meeting").respond_to_invitation(token, answer)
            attendee = await self._attendee(token)
            return await self._rsvp_page(request, token, attendee, just_answered=attendee is not None)
