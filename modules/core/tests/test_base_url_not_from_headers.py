# SPDX-License-Identifier: Apache-2.0
"""The install's public address cannot be set by whoever sends a request.

Every request's Origin / X-Current-URL header was written into the stored base_url (unless an
admin had locked it, off by default). Those headers are whatever the sender writes, so an
anonymous request could repoint base_url at its own domain — and the next password-reset email
carried its token there: account takeover, the administrator's included. The address is now
learned only from a signed-in administrator, and only when the origin names the host the
request actually arrived on.

Run: ./fullfinity-server -c config.yaml test --module core -k base_url_not_from_headers
"""
from starlette.requests import Request

import fullfinity.engine.middleware as middleware
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


def _request(host, current_url=None, origin=None):
    headers = [(b"host", host.encode())]
    if current_url:
        headers.append((b"x-current-url", current_url.encode()))
    if origin:
        headers.append((b"origin", origin.encode()))
    return Request({"type": "http", "method": "GET", "path": "/api/x", "query_string": b"",
                    "headers": headers})


class TestBaseUrlNotFromHeaders(TestCase):
    async def setUp(self):
        await super().setUp()
        Params = get_model("Params")
        for name in ("base_url", "base_url_locked"):
            existing = await Params.filter(name=name).first()
            if existing:
                await existing.delete()
        await Params.create(name="base_url", value="https://erp.example.com")
        # Two callers, by their groups as the request path reads them.
        self.env.user_registry[910001] = {"group_names": ["core_internal", "core_admin"]}
        self.env.user_registry[910002] = {"group_names": ["core_internal"]}
        self.addCleanup(lambda: [self.env.user_registry.pop(i, None) for i in (910001, 910002)])

    async def _stored(self):
        self.env._param_cache.pop("base_url", None)
        return (await get_model("Params").filter(name="base_url").first()).value

    async def test_an_admin_on_the_real_host_updates_it(self):
        await middleware._learn_base_url(
            _request("erp.newdomain.com", current_url="https://erp.newdomain.com/app/1"), 910001)
        self.assertEqual(await self._stored(), "https://erp.newdomain.com")

    async def test_a_header_naming_another_host_is_ignored_even_for_an_admin(self):
        await middleware._learn_base_url(
            _request("erp.example.com", current_url="https://evil.example/x"), 910001)
        await middleware._learn_base_url(
            _request("erp.example.com", origin="https://evil.example"), 910001)
        self.assertEqual(await self._stored(), "https://erp.example.com")

    async def test_a_non_admin_cannot_change_it(self):
        await middleware._learn_base_url(
            _request("evil.example", current_url="https://evil.example/x"), 910002)
        self.assertEqual(await self._stored(), "https://erp.example.com")

    async def test_the_request_path_no_longer_learns_it_for_anyone(self):
        """The anonymous route: the per-request database setup used to write the header in."""
        import inspect

        source = inspect.getsource(middleware.RequestMiddleware)
        self.assertNotIn("update_base_url_if_unlocked(", source,
                         "the request middleware writes base_url from request headers again")
