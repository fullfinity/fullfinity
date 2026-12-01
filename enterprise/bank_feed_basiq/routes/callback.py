# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Basiq's return address — ONE fixed URL, because Basiq knows only one.

The Consent UI does not take a return address per session: it sends the user to the single
"Redirect URL" set in the Basiq Dashboard (Customise UI → External URLs), appending the
`state` it was launched with and the `jobIds` of the connections made. The shared bank-feed
return address carries the connection id in its path, which no single dashboard value can
match, so this route is the one address the admin enters there. The connection is found by
the echoed `state` — the single-use nonce the connect minted — and handed to the shared
callback, which re-checks that nonce in constant time, burns it and finalizes exactly as it
does for every other provider.
"""

from fastapi import Request

from fullfinity.engine.base import elevate_ctx, get_model
from fullfinity.engine.controller import Controller, route
from fullfinity.enterprise.bank_feed.routes.callback import BankFeedCallbackController

_MODULE = "bank_feed_basiq"
CALLBACK_PATH = "/api/bank_feed/basiq/callback"


class BasiqCallbackController(Controller):
    _name = "bank_feed_basiq_callback"

    @route(CALLBACK_PATH, methods=["GET"], auth="none")
    async def handle_basiq_callback(self, request: Request):
        elevate_ctx.set(True)
        state = request.query_params.get("state") or ""
        connection = None
        if state:
            connection = await get_model("BankFeedConnection").filter(
                reference=state, integration__module__identifier=_MODULE,
            ).first()
        # No match answers exactly like a wrong nonce (id 0 resolves to nothing), so a
        # probe learns nothing the shared callback would not tell it.
        return await BankFeedCallbackController().handle_callback(
            request, connection.id if connection else 0
        )
