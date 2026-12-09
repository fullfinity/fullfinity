# SPDX-License-Identifier: Apache-2.0
"""The first visit after a module update must reach the website, not the staff login.

Reproduced on a running server: update any module, then ask for `/` four times. The answers
were `307 200 200 200`. The first request was redirected to `/app`, and from there to the
login page.

The per-database composition of the controllers is cached, and the first transaction that
notices another process changed the module set clears it. The middleware had already composed
it before the handler ran, so by the time the root route looked the `web` controller up there
was nothing there. The lookup fell back to core's base controller, whose root sends everyone to
`/app`. Every visitor after the first was fine, because by then the middleware had composed it
again.

So the lookup composes what is missing instead of falling back, and both the middleware and the
lookup ask the one helper that does it.

Run: ./fullfinity-server -c config.yaml test --module website -k root_after_module_change
"""

from fullfinity.engine import web_page
from fullfinity.engine.controller import (
    clear_db_controller_cache,
    ensure_controllers_for_db,
    get_controller_for_db,
)
from fullfinity.engine.testing import TestCase


class TestRootAfterModuleChange(TestCase):
    def _forget(self):
        """What the first transaction after another process's module change does."""
        clear_db_controller_cache(self.env.db_name)
        self.addCleanup(clear_db_controller_cache, self.env.db_name)

    async def test_the_helper_composes_a_dropped_composition(self):
        self._forget()
        self.assertIsNone(get_controller_for_db("web", self.env.db_name))
        installed = await ensure_controllers_for_db(self.env.db_name)
        self.assertIn("website", installed)
        composed = get_controller_for_db("web", self.env.db_name)
        self.assertIsNotNone(composed, "the web controller was not composed again")
        self.assertIn(
            "WebControllerWebsite", [klass.__name__ for klass in composed.__mro__],
            "the composed controller lacks the website's own part",
        )

    async def test_the_root_lookup_never_falls_back_to_core(self):
        self._forget()
        real = web_page._request_db
        web_page._request_db = lambda request: self.env.db_name
        self.addCleanup(setattr, web_page, "_request_db", real)

        controller = await web_page._get_web_controller(object())
        self.assertIn(
            "WebControllerWebsite", [klass.__name__ for klass in type(controller).__mro__],
            "the root was answered by core's controller, which sends a visitor to /app",
        )
