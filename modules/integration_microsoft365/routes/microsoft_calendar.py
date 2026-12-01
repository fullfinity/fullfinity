# SPDX-License-Identifier: Apache-2.0
from fastapi import Request
from fastapi.responses import RedirectResponse

from fullfinity.engine.base import *

from ..models._graph import complete_calendar_connect


class MicrosoftCalendarAuthController(Controller):
    _name = "microsoft_calendar_auth"

    @route("/microsoft_calendar_auth", methods=["GET"], auth="internal")
    async def microsoft_calendar_auth(self, request: Request):
        """OAuth redirect handler for calendar sync: redeem the state (it must have been
        started by this same signed-in user), exchange the code and store the Graph tokens on
        that user, then return to where the connection was started."""
        code = request.query_params.get("code")
        if not code:
            raise UserError(t("Microsoft 365 sign-in was cancelled or refused. Start the connection again."))
        return_url = await complete_calendar_connect(code, request.query_params.get("state"))
        return RedirectResponse(url=return_url)
