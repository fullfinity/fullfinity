# SPDX-License-Identifier: Apache-2.0
"""Every stateless token a public route verifies is signed for ONE database.

One server hosts several databases under one SECRET_KEY, and record ids are sequential in
each. An HMAC over ids alone is therefore valid on every database the server hosts: a signed
file URL from one tenant served the attachment with the same id from another, and a campaign
unsubscribe link acted on another tenant's contact. Nothing raises when it happens — the
foreign token simply verifies — so this is pinned in code, not prose: module code signs with
`engine.utils.database_signing_key()`, and reading SECRET_KEY directly is refused here unless
the file is on the allowlist below with the reason its signature cannot cross databases.
"""

import os
import re

import fullfinity
from fullfinity.engine.testing import TestCase

# path (relative to the package) -> why its direct SECRET_KEY use is database-safe.
_ALLOWED = {
    # The bounce token signs `bounce-webhook:<db_name>` — bound already, and it is pasted into
    # each mail provider's settings, so changing its derivation would break configured webhooks.
    "modules/core/models/email_message.py",
    # The MCP consent token signs a user id + the shown authorize parameters and is only
    # accepted from that user's own session on the database serving the request.
    "enterprise/mcp/routes/oauth.py",
}

_READ = re.compile(r"""(?:get_config|require_secret)\(\s*["']SECRET_KEY["']""")


class TestDatabaseBoundSignatures(TestCase):
    def test_module_code_never_signs_with_the_server_wide_key(self):
        root = os.path.dirname(os.path.abspath(fullfinity.__file__))
        offenders = []
        for top in ("modules", "enterprise"):
            for dirpath, _dirs, files in os.walk(os.path.join(root, top)):
                if f"{os.sep}tests" in dirpath:
                    continue
                for name in files:
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, name)
                    rel = os.path.relpath(path, root).replace(os.sep, "/")
                    with open(path, encoding="utf-8") as fh:
                        if _READ.search(fh.read()) and rel not in _ALLOWED:
                            offenders.append(rel)
        self.assertEqual(
            offenders, [],
            "These read SECRET_KEY directly; a token they sign is valid on every database the "
            "server hosts. Sign with engine.utils.database_signing_key() instead.",
        )

    def test_the_allowlist_has_no_dead_entries(self):
        root = os.path.dirname(os.path.abspath(fullfinity.__file__))
        for rel in _ALLOWED:
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                self.assertTrue(_READ.search(fh.read()), f"{rel} no longer reads SECRET_KEY; drop it")

    async def test_the_key_differs_per_database(self):
        from fullfinity.engine.base import env_ctx
        from fullfinity.engine.utils import database_signing_key

        env = env_ctx.get()
        own = env.db_name
        mine = database_signing_key()
        env.db_name = f"{own}_another_tenant"
        try:
            theirs = database_signing_key()
        finally:
            env.db_name = own
        self.assertNotEqual(mine, theirs)
