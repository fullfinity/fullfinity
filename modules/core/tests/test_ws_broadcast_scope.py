# SPDX-License-Identifier: Apache-2.0
"""A broadcast must not cross databases.

Each worker holds ONE flat `clients` dict — token -> its live sockets — shared by every database
served by that process. So "broadcast" at the transport layer means *every tab on this
server*, not *every tab of this tenant*. Anything acting on the receiving page (reload it,
move a marker on a map, refetch a work list) has to say which database it is for, or it
lands in unrelated customers' browsers.

`client_dbs` records each socket's database at connect; `publish_broadcast(msg, db_name=…)`
filters through it. These tests pin both halves — the filter itself, and the fact that the
frames which carry or act on tenant data pass a db.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import InternalError
from fullfinity.engine.testing import TestCase
from fullfinity.engine import websocket as ws


class _FakeSocket:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(text)


class WebSocketBroadcastScopeTest(TestCase):
    def _connect(self, token, db_name):
        """Register a fake socket the way the WS endpoint does."""
        sock = _FakeSocket()
        ws.attach_socket(token, sock)
        if db_name:
            ws.client_dbs[token] = db_name
        self.addCleanup(lambda: ws.detach_socket(token, sock))
        self.addCleanup(lambda: ws.client_dbs.pop(token, None))
        return sock

    async def test_a_scoped_broadcast_reaches_only_that_database(self):
        ours = self._connect("tok-ours", "tenant_a")
        theirs = self._connect("tok-theirs", "tenant_b")

        await ws._deliver_local({"broadcast": True, "db": "tenant_a", "message": {"type": "x"}})

        assert len(ours.sent) == 1, "the frame must reach the database it was addressed to"
        assert theirs.sent == [], (
            "a broadcast addressed to one database reached another tenant's socket — the "
            "clients dict is worker-wide, so every broadcast that acts on the page must be scoped"
        )

    async def test_a_socket_with_no_database_is_never_in_a_scoped_audience(self):
        """A live-chat visitor / POS customer display registers no database. It is not an
        app tab, so a tenant-scoped frame is not addressed to it."""
        anonymous = self._connect("tok-anon", None)

        await ws._deliver_local({"broadcast": True, "db": "tenant_a", "message": {"type": "x"}})

        assert anonymous.sent == [], "an unscoped socket must not receive a db-scoped broadcast"

    async def test_a_broadcast_without_a_database_is_refused(self):
        """A NEW caller that forgets the database must fail where it is written, not leak.

        Pinning existing callers can't catch the next one, so the refusal is in the
        signature itself: `db_name` is required and a blank one raises."""
        with self.assertRaises(TypeError):
            await ws.publish_broadcast({"type": "x"})
        for blank in (None, ""):
            with self.assertRaises(InternalError):
                await ws.publish_broadcast({"type": "x"}, db_name=blank)

    async def test_an_unaddressed_envelope_reaches_no_one(self):
        """Fails closed: an envelope naming no database reaches nobody, not every tenant."""
        a = self._connect("tok-a", "tenant_a")
        b = self._connect("tok-b", "tenant_b")

        await ws._deliver_local({"broadcast": True, "message": {"type": "x"}})

        assert a.sent == [] and b.sent == []

    async def test_the_module_reload_frame_is_addressed_to_this_database(self):
        sent = []

        async def capture(message, *, db_name, same_code=False):
            sent.append((message, db_name, same_code))

        original, ws.publish_broadcast = ws.publish_broadcast, capture
        try:
            await ws.broadcast_app_reload("tenant_a")
        finally:
            ws.publish_broadcast = original

        assert sent == [(ws._APP_RELOAD, "tenant_a", True)], (
            f"the app-reload frame must be addressed to its database, and passed on only by "
            f"servers running the build that sent it, got {sent} — otherwise installing a module "
            f"in one tenant reloads every other tenant's open pages, and an update reloads tabs "
            f"onto the old server before the new code serves"
        )

    async def test_the_permissions_frame_is_addressed_to_this_database(self):
        sent = []

        async def capture(message, *, db_name, same_code=False):
            sent.append((message, db_name))

        env = env_ctx.get()
        original, ws.publish_broadcast = ws.publish_broadcast, capture
        try:
            await ws.broadcast_permissions_update()
        finally:
            ws.publish_broadcast = original

        assert sent and sent[0][1] == env.db_name, (
            f"a permissions refresh must be scoped to {env.db_name!r}, got {sent}"
        )
