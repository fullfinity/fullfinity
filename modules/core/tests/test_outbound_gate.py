# SPDX-License-Identifier: Apache-2.0
"""The outbound gate: a module file that opens network connections must say where it stands in a
copy of the database. A provider that forgets would work in production and quietly email, charge
or file from every staging copy — so this is checked, not documented.

Run: ./fullfinity-server -c config.yaml test --module core -k test_outbound_gate
"""
import os

from fullfinity.engine.outbound_gate import check_outbound, scan_source
from fullfinity.engine.testing import TestCase


class TestOutboundGate(TestCase):
    async def test_a_file_with_no_network_is_ignored(self):
        self.assertIsNone(scan_source("import json\n"))

    async def test_an_unguarded_network_file_fails(self):
        self.assertIsNotNone(scan_source(
            "import httpx\n\nasync def charge():\n    await httpx.AsyncClient().post('https://x')\n"))

    async def test_a_nested_import_still_counts(self):
        self.assertIsNotNone(scan_source("async def f():\n    import httpx\n"))
        self.assertIsNotNone(scan_source("from urllib.request import urlopen\n"))

    async def test_each_stance_passes(self):
        for stance in ("await self.api_base_url(A, B)", "await is_live()",
                       "await self.refuse_unless_live()"):
            self.assertIsNone(scan_source(f"import httpx\n\nasync def f(self):\n    {stance}\n"),
                              stance)
        self.assertIsNone(scan_source("# outbound: reads public exchange rates.\nimport httpx\n"))

    async def test_an_unrelated_is_live_method_is_not_a_stance(self):
        self.assertIsNotNone(scan_source(
            "import httpx\n\nasync def f(promo):\n    promo.is_live(today)\n"))

    async def test_a_declaration_needs_a_reason(self):
        self.assertIsNotNone(scan_source("# outbound:\nimport httpx\n"))

    async def test_the_tree_is_clean(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))))
        self.assertEqual(check_outbound(repo_root), [])
