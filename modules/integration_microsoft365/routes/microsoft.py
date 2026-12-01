# SPDX-License-Identifier: Apache-2.0
from fastapi import Request
from fastapi.responses import RedirectResponse

from fullfinity.engine.base import *

from ..models._microsoft import complete_mail_connect


class MicrosoftMailAuthController(Controller):
    _name = "microsoft_mail_auth"

    @route("/microsoft_mail_auth", methods=["GET"], auth="internal")
    async def microsoft_mail_auth(self, request: Request):
        """OAuth redirect handler: redeem the single-use state the flow started with, exchange
        the code and store the tokens on the mail server(s) that state names, then return the
        user to the form."""
        code = request.query_params.get("code")
        if not code:
            # Microsoft's error_description carries trace ids; the user needs the outcome.
            raise UserError(t("Microsoft 365 sign-in was cancelled or refused. Start the connection again."))
        return_url = await complete_mail_connect(code, request.query_params.get("state"))
        return RedirectResponse(url=return_url)
