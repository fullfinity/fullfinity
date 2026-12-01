# SPDX-License-Identifier: Apache-2.0
"""App code asks `client_ip(request)` for the caller's address — it never reads the forwarding
header itself.

`X-Forwarded-For` is whatever the client wrote. Read directly, a new value per request beats a
per-address limit and puts a lie in an audit trail; the server's proxy handling already resolves
the real peer from it when, and only when, a trusted proxy sent it. Checkout shipped that
mistake, was fixed, and the deploy sign-up shipped it again — so it is pinned here.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k ClientIpSingleAnswer
"""
import os
import re

from fullfinity.engine.testing import TestCase

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")
_READ = re.compile(r"""headers\s*(?:\.get\(|\[)\s*["'](?:x-forwarded-for|x-real-ip|cf-connecting-ip)["']""", re.I)


class TestClientIpSingleAnswer(TestCase):
    def test_no_app_code_reads_a_forwarding_header(self):
        offenders = []
        for root in _ROOTS:
            for dirpath, _dirs, files in os.walk(os.path.join(_REPO, root)):
                if "/tests" in dirpath or "__pycache__" in dirpath:
                    continue
                for name in files:
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, name)
                    with open(path, encoding="utf-8") as fh:
                        for number, line in enumerate(fh, 1):
                            if _READ.search(line):
                                offenders.append(f"{os.path.relpath(path, _REPO)}:{number}")
        self.assertEqual(offenders, [], "read the caller's address with client_ip(request)")

    def test_the_scan_sees_the_shape_it_forbids(self):
        self.assertTrue(_READ.search('fwd = request.headers.get("x-forwarded-for")'))
        self.assertTrue(_READ.search("request.headers['X-Real-IP']"))
