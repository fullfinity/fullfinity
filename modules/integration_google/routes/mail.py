# SPDX-License-Identifier: Apache-2.0
from fastapi import Request
from fastapi.responses import RedirectResponse

from fullfinity.engine.base import *

from ..models._google import complete_mail_connect


class GoogleMailAuthController(Controller):
    _name = "google_mail_auth"

    @route("/gmail_mail_auth", methods=["GET"], auth="internal")
    async def gmail_mail_auth(self, request: Request):
        """OAuth redirect handler: redeem the single-use state the flow started with, exchange
        the code and store the tokens on the mail server(s) that state names, then return the
        user to the form."""
        code = request.query_params.get("code")
        if not code:
            raise UserError(t("Google sign-in was cancelled or refused. Start the connection again."))
        return_url = await complete_mail_connect(code, request.query_params.get("state"))
        return RedirectResponse(url=return_url)
