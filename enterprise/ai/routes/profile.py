# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Whether this install offers AI, answered inside the profile every client already loads.

This used to be its own endpoint, and asking it cost a 404 on every install that does not
have the module. Routes are registered process-wide and dispatched per database, so a route
belonging to an uninstalled module is not absent — it answers 404. That is a correct answer
to "is AI here", but it is delivered through the browser's error channel, so every user of
every install without the module got a red line in their console at startup for a question
that had already been answered correctly.

`/api/load_profile` is the right place for it: it is fetched once at startup regardless, and
it already carries the install-wide flags of exactly this shape (`_x`, `_ver`, seat status).
Riding along costs no round trip at all, and an install without this module composes a
`main` controller that never includes this class — so the key is simply absent, the client
reads it as false, and nothing is asked.

`_ai` is a HINT, not a gate: it decides whether an affordance is drawn, nothing more. Every
capability behind it (`/api/ai/ask`, `/ask/stream`, `/thread`) asks `is_enabled()` again on
its own, which puts the licence question to the sealed gate. Spoofing this flag — by any
means, including a custom module — buys a button that answers "AI is not set up on this
system."
"""
from fastapi import Request

from fullfinity.engine.controller import Controller, route

from ..services.client import is_enabled


class AiProfileController(Controller):
    _name = "ai_profile"
    # `main`, the base that declares `/api/load_profile`. Extensions compose into its MRO
    # per database, so `super()` below is core's implementation and this override runs only
    # where the module is installed.
    __inherit__ = "main"

    # Re-declared with the base's own path and verbs. A route is identified by (path,
    # methods), so this resolves onto core's entry and replaces it — that IS the override.
    # Matching the method name is not what makes it one, and an override that only shares
    # the name would never be reached.
    @route("/api/load_profile", methods=["GET"], auth="internal")
    async def load_profile(self, request: Request):
        profile = await super().load_profile(request)
        # Folds in all three conditions that mean "there is nothing here to press": the
        # licence, the company's AI toggle, and whether a key is saved.
        profile["_config"]["_ai"] = await is_enabled()
        return profile
