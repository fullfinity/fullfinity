# SPDX-License-Identifier: Apache-2.0
"""No route a module serves sits under a path the middleware treats as needing no database.

`DB_FREE_PATHS` lets the middleware skip database resolution for paths that never touch one
(static files, the control panel). A route registered under one of those prefixes still runs —
with no database bound — and answers 500 to every caller. That is how Fullfinity ID's discovery
document and signing keys, and the MCP connector's OAuth discovery (all under /.well-known/),
failed on every install: the prefix had been added for browser probes, and the modules that later
served real endpoints there were never told.

Read from the source, so it covers every module on disk, installed here or not.

Run: ./fullfinity-server -c config.yaml test --module core -k db_free_paths
"""

import re
from pathlib import Path

from fullfinity.engine.middleware import RequestMiddleware
from fullfinity.engine.testing import TestCase

ROOT = Path(__file__).resolve().parents[4]
ROUTE = re.compile(r'@route\(\s*["\'](/[^"\']*)["\']')


class TestDbFreePathsHoldNoRoutes(TestCase):
    def test_no_module_route_is_under_a_db_free_prefix(self):
        routes = []
        for base in ("fullfinity/modules", "fullfinity/enterprise", "custom"):
            for path in sorted((ROOT / base).glob("*/routes/**/*.py")):
                for match in ROUTE.finditer(path.read_text(encoding="utf-8")):
                    routes.append((match.group(1), str(path.relative_to(ROOT))))
        self.assertGreater(len(routes), 100, "the scan found almost no routes — it is looking wrong")
        clashes = sorted(f"{url} ({where})" for url, where in routes
                         if url.startswith(RequestMiddleware.DB_FREE_PATHS))
        self.assertEqual(clashes, [], "these routes run with no database bound and always fail")
