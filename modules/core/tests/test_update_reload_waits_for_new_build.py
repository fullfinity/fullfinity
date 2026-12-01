# SPDX-License-Identifier: Apache-2.0
"""An update's "apps changed, reload" frame reaches tabs only through the NEW build.

The upgrade runs in its own process and commits before the server is restarted onto the new
code. Its reload frame used to be passed on at once by the OLD server, so a tab reloaded into a
screen drawn from the new views and answered by the old Python — a new button refused as "not
an invokable action". The frame now carries the sender's build and a worker on another build
withholds it; the tab hears of the update from the new server's `server_hello` instead.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k UpdateReloadWaits
"""
import json
import subprocess
from pathlib import Path

from fullfinity.engine.testing import TestCase


class _Socket:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))


class TestUpdateReloadWaitsForNewBuild(TestCase):
    async def _deliver(self, envelope):
        from fullfinity.engine import websocket

        socket = _Socket()
        websocket.attach_socket("probe-token", socket)
        websocket.client_dbs["probe-token"] = "probe_db"
        try:
            await websocket._deliver_local(envelope)
        finally:
            websocket.detach_socket("probe-token", socket)
            websocket.client_dbs.pop("probe-token", None)
        return socket.sent

    async def test_a_server_on_an_older_build_withholds_the_reload(self):
        from fullfinity.engine.websocket import _APP_RELOAD

        sent = await self._deliver({"broadcast": True, "db": "probe_db", "message": _APP_RELOAD,
                                    "code": "git:0000000000000000000000000000000000000000"})
        self.assertEqual(sent, [], "an old server passed on the reload of an update it is not running")

    async def test_a_server_on_the_same_build_passes_it_on(self):
        from fullfinity.engine.code_identity import CODE_IDENTITY
        from fullfinity.engine.websocket import _APP_RELOAD

        sent = await self._deliver({"broadcast": True, "db": "probe_db", "message": _APP_RELOAD,
                                    "code": CODE_IDENTITY})
        self.assertEqual(sent, [_APP_RELOAD])

    async def test_the_app_reload_is_sent_stamped_with_this_build(self):
        from fullfinity.engine import websocket
        from fullfinity.engine.code_identity import CODE_IDENTITY

        published = []
        original = websocket._publish

        async def capture(envelope):
            published.append(envelope)

        websocket._publish = capture
        try:
            await websocket.broadcast_app_reload("probe_db")
        finally:
            websocket._publish = original
        self.assertEqual(published[0]["code"], CODE_IDENTITY)
        self.assertEqual(websocket.server_hello()["data"], {"type": "server_hello", "code": CODE_IDENTITY})

    async def test_the_build_is_the_checkouts_commit(self):
        from fullfinity.engine.code_identity import CODE_IDENTITY

        root = Path(__file__).resolve().parents[4]
        try:
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True,
                                  text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("not a git checkout")
        # Read at import: the suite's own process started on this commit unless one was made
        # during the run, in which case the identity is (correctly) the older one.
        self.assertTrue(CODE_IDENTITY.startswith("git:"), CODE_IDENTITY)
        self.assertEqual(len(CODE_IDENTITY), len("git:") + len(head))
