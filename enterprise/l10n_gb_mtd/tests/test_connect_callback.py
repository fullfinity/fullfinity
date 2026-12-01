# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The HMRC sign-in return is public (the browser comes back from HMRC with no session), so the
company's one-time nonce is the only thing tying a return to the connect a user started.

An `?error=` return used to burn that nonce without being asked for it: anyone could hit
`/api/l10n_gb_mtd/connected/<company id>?error=x` — ids are sequential — and abort every
in-flight connection. A return that does not echo the nonce now changes nothing.
"""

from types import SimpleNamespace

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.enterprise.l10n_gb_mtd.routes.callback import HmrcConnectCallback


class TestHmrcCallbackNeedsTheNonce(TestCase):
    async def setUp(self):
        with elevate():
            self.company = await get_model("Company").filter().order_by("id ASC").first()
            with as_company(self.company.id):
                self.integration = await get_model("Integration").hmrc()
                self.integration.hmrc_connect_nonce = "the-real-nonce"
                await self.integration.save()

    async def _nonce(self):
        with elevate(), as_company(self.company.id):
            return (await get_model("Integration").hmrc()).hmrc_connect_nonce

    async def _return(self, **params):
        request = SimpleNamespace(query_params=params, headers={}, cookies={})
        return await HmrcConnectCallback().connected(request, self.company.id)

    async def test_an_error_return_without_the_nonce_changes_nothing(self):
        await self._return(error="access_denied")
        self.assertEqual(await self._nonce(), "the-real-nonce")

    async def test_an_error_return_with_a_wrong_nonce_changes_nothing(self):
        await self._return(error="access_denied", state="guessed")
        self.assertEqual(await self._nonce(), "the-real-nonce")

    async def test_the_genuine_error_return_ends_the_attempt(self):
        await self._return(error="access_denied", state="the-real-nonce")
        self.assertFalse(await self._nonce())
