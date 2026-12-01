# SPDX-License-Identifier: Apache-2.0
"""Public short-link redirect for tracked campaign links.

A campaign link points at ``/r/<code>``; this counts the click and 302s to the destination
with the UTM params merged in. Anonymous (``auth="public"``) and read-mostly — the only write
is the click counter, done under ``elevate()``."""

from fastapi import Request
from fastapi.responses import RedirectResponse

from fullfinity.engine.base import get_model, elevate
from fullfinity.engine.controller import Controller, route


class LinkTrackerController(Controller):
    _name = "campaign_link_tracker"

    @route("/r/{code}", methods=["GET"], auth="public")
    async def redirect(self, request: Request, code: str):
        with elevate():
            LinkTracker = get_model("LinkTracker")
            link = await LinkTracker.filter(code=code).first()
            if not link:
                return RedirectResponse(url="/", status_code=302)
            await link.update(click_count=link.click_count + 1)
            target = await link.target_url()
        return RedirectResponse(url=target, status_code=302)
