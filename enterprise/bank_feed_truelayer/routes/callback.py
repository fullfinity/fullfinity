# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""TrueLayer's return address — ONE fixed URL, because TrueLayer insists on it.

TrueLayer accepts a `redirect_uri` only if it matches, exactly ("including https:// and any
path"), an address registered against the app in its Console. The shared bank-feed return
address carries the connection id in its path, so every connection would be a new address
nobody registered and the bank dialog would refuse to start. This route is the one address
the admin registers; the connection is found by the `state` TrueLayer echoes — the single-use
nonce the connect minted — and handed to the shared callback, which re-checks that nonce in
constant time, burns it and finalizes exactly as it does for every other provider.
"""

from fastapi import Request

from fullfinity.engine.base import elevate_ctx, get_model
from fullfinity.engine.controller import Controller, route
from fullfinity.enterprise.bank_feed.routes.callback import BankFeedCallbackController

_MODULE = "bank_feed_truelayer"
CALLBACK_PATH = "/api/bank_feed/truelayer/callback"


class TrueLayerCallbackController(Controller):
    _name = "bank_feed_truelayer_callback"

    @route(CALLBACK_PATH, methods=["GET"], auth="none")
    async def handle_truelayer_callback(self, request: Request):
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
