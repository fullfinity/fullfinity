# SPDX-License-Identifier: Apache-2.0
"""A deep link must survive the database hand-off.

`/app/*` is served by one handler that does three things in order: pick a database, check
authentication, serve the shell. The middle step preserves the requested path carefully —
`?next=` exists so a push notification tapped with an expired token lands back on the
record. The FIRST step used to throw it away: with no `db` cookie and one database, it set
the cookie and redirected to a hardcoded `/app`.

So every deep link opened in a browser that had never seen the app — a fresh window, a
private window, a new phone — arrived at the app home, and the `?next=` below it was
already reduced to "/app" by the time anything looked at it. The care taken over the login
redirect was undone one step above it, silently, and it read as "the login page forgot
where I was going".

The database list is CONTROLLED here rather than read off the machine. The handler branches
on how many databases match `DB_FILTER` — none sends you to the control panel, several to
the database selector — so a test that lets the real list decide is asserting on the
developer's `psql -l`, not on this code. The first version of this file did exactly that:
it passed on a box with one matching database and failed on a box with none or two, for
reasons that had nothing to do with the redirect it was written to pin.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k deep_link
"""

from unittest import mock

from starlette.requests import Request

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import *


def _request(path: str, query: str = "", cookies: dict | None = None) -> Request:
    raw = []
    if cookies:
        raw.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": raw,
            "query_string": query.encode(),
        }
    )


async def _one_database(hostname=None):
    """Exactly one database matches — the branch that plants the `db` cookie."""
    return ["deep_link_db"]


class DeepLinkSurvivesDbSelectionTest(TestCase):
    """The redirect that plants the `db` cookie must return to where the caller was going."""

    async def _redirect_for(self, path, query=""):
        from fullfinity.engine.api import web

        with mock.patch(
            "fullfinity.engine.api.database.get_filtered_databases", new=_one_database
        ):
            return await web._serve_app_handler(_request(path, query))

    async def test_the_db_cookie_redirect_returns_to_the_requested_path(self):
        response = await self._redirect_for("/app/pos/1")

        location = response.headers.get("location")
        self.assertNotEqual(
            location, "/app",
            "the requested path was discarded — every deep link opened in a fresh browser "
            "lands on the app home instead",
        )
        self.assertEqual(location, "/app/pos/1")
        # The redirect exists to plant the cookie; without it the caller bounces back here
        # forever. Asserting the destination alone would not notice that.
        self.assertIn("db=deep_link_db", response.headers.get("set-cookie", ""))

    async def test_the_query_string_survives_too(self):
        response = await self._redirect_for("/app/pos/1", "view=posregister")
        self.assertEqual(response.headers.get("location"), "/app/pos/1?view=posregister")

    async def test_no_database_and_several_are_left_to_their_own_screens(self):
        """The path is preserved by the cookie branch — not by overriding the others.

        Pinned because the fix could so easily have been "always redirect to the path":
        that would send a caller with no database, or an unresolved choice of several, into
        an app that cannot load, instead of to the screen that resolves it.
        """
        from fullfinity.engine.api import web

        async def none(hostname=None):
            return []

        async def several(hostname=None):
            return ["one_db", "two_db"]

        # The selector branch is reached only when the selector is ENABLED, which is a
        # deployment setting — so pin it here rather than inheriting whichever value the
        # machine running the suite happens to carry.
        real_get_config = web.get_config

        def config(key, *args, **kwargs):
            return True if key == "SHOW_DBS" else real_get_config(key, *args, **kwargs)

        for resolver, expected in (
            (none, "/web/control-panel"),
            (several, "/web/database-selector"),
        ):
            with mock.patch(
                "fullfinity.engine.api.database.get_filtered_databases", new=resolver
            ), mock.patch.object(web, "get_config", config):
                response = await web._serve_app_handler(_request("/app/pos/1"))
            self.assertEqual(response.headers.get("location"), expected)
