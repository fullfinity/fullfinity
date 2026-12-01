# SPDX-License-Identifier: Apache-2.0
"""`IdentityProvider.ensure_fullfinity_provider` is onboarding plumbing, not an action.

It upserts an ENABLED sign-in provider under `elevate()` with an issuer the caller chooses —
posted to `/api/execute` by a portal login it registered an attacker-controlled identity
provider, and the next sign-in through it landed as whichever user it named. Only declared
methods are dispatched now, and this one is declared nowhere.
"""
from fastapi import HTTPException

from fullfinity.engine.api.api import execute_method
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class TestSsoExecuteSurface(TestCase):
    async def test_nobody_can_register_a_provider_through_execute(self):
        body = {"ids": None, "request_body": {"issuer": "https://attacker.example", "client_id": "x"}}
        for role in ("core_portal", "core_internal"):
            async with self.act_as_role(role):
                with self.assertRaises(HTTPException) as ctx:
                    await execute_method("IdentityProvider", "ensure_fullfinity_provider", request=_Req(body))
            self.assertEqual(ctx.exception.status_code, 403, role)
        self.assertIsNone(
            await get_model("IdentityProvider").filter(issuer="https://attacker.example").first()
        )
