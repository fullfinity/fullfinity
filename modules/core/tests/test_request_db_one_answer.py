# SPDX-License-Identifier: Apache-2.0
"""Guard: "which database is this request for?" has ONE answer — `current_session_db`.

The middleware resolves a request's database: the X-DB-NAME header, else the `db` cookie, else
the deployment's own answer (`resolve_deployment_db`: DEFAULT_DB, or the only database). Code
that re-asked the question by reading the `db` cookie itself got a different answer whenever
there was no cookie — and no cookie is the NORMAL case for a crawler or a first visit on a
single-database deployment. It shipped four times, all silent:
  * public pages bounced cookie-less visitors to plant a cookie — crawlers looped, sites unindexed;
  * route dispatch fell back to the composition of every module on disk — /sitemap.xml crashed
    on a field from a module the database does not have;
  * the company logo endpoint showed the generic logo;
  * the attendance kiosk built its links with no database.

So reading the raw cookie is limited to the code that IMPLEMENTS the answer or must see the
cookie itself. Everything else calls `current_session_db(request)`.
"""

import pathlib
import re

from fullfinity.engine.testing import TestCase

ROOTS = ("fullfinity", "custom")
RAW_DB_COOKIE = re.compile(r"""cookies\.get\(\s*["']db["']""")

# path → why it may read the raw cookie. Keep short; each entry is a place the question is
# answered, not asked.
ALLOWED = {
    "fullfinity/engine/middleware.py": "the resolver itself, and its stale-cookie cleanup",
    "fullfinity/engine/api/auth.py": "current_session_db's fallback when no request env exists",
    "fullfinity/engine/web_page.py": "public_db_bounce detects a cookie naming a gone database",
    "fullfinity/engine/api/web.py": "the app shell plants the session-binding cookie",
}


class TestRequestDbOneAnswer(TestCase):
    async def test_no_other_code_reads_the_db_cookie(self):
        offenders = []
        for root in ROOTS:
            for path in pathlib.Path(root).rglob("*.py"):
                rel = path.as_posix()
                if "/tests/" in rel or rel in ALLOWED:
                    continue
                for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if RAW_DB_COOKIE.search(line):
                        offenders.append(f"{rel}:{number}")
        self.assertEqual(
            offenders, [],
            "These read the `db` cookie directly. Use current_session_db(request) "
            "(fullfinity.engine.api.auth) — a request without the cookie still has a database: "
            + ", ".join(offenders),
        )

    async def test_allowlist_has_no_dead_entries(self):
        for rel in ALLOWED:
            text = pathlib.Path(rel).read_text(encoding="utf-8")
            self.assertTrue(RAW_DB_COOKIE.search(text), f"{rel} no longer reads the cookie — drop it from ALLOWED")
