# SPDX-License-Identifier: Apache-2.0
"""A portal contact reaches `/api/execute` only for the portal's own `allowed_actions`.

The portal serves its documents through contact-scoped routes; the backend's generic method
endpoint was nonetheless open to a portal login for ANY public method — including
`PortalAccess.document_url`, which mints a magic link to any document, and every backend button
the portal never offers. Both are refused at the door now.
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


class TestPortalExecuteSurface(TestCase):
    async def _refused(self, model, method, body):
        with self.assertRaises(HTTPException) as ctx:
            await execute_method(model, method, request=_Req(body))
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_portal_user_cannot_mint_magic_links(self):
        contact = (await get_model("Contact").create(name="Magic Link Target"))[0]
        body = {"ids": None, "request_body": {"model": "Contact", "record_id": contact.id}}
        async with self.act_as_role("core_portal"):
            await self._refused("PortalAccess", "document_url", body)
        # Nor staff: a class helper nobody declared is not an action.
        async with self.act_as_role("core_internal"):
            await self._refused("PortalAccess", "document_url", body)

    async def test_portal_user_cannot_press_backend_buttons(self):
        """`action_create_portal_account` is a real button — on the BACKEND contact form. A
        portal contact is offered only what the portal lists, never the backend's buttons."""
        contact = (await get_model("Contact").create(name="Backend Button Target"))[0]
        async with self.act_as_role("core_portal"):
            await self._refused("Contact", "action_create_portal_account", {"ids": [contact.id]})
