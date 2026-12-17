# SPDX-License-Identifier: Apache-2.0
"""The app shell runs only the scripts it carries — every one nonce-stamped, per response.

What must hold, because each failure is silent in a different direction:

* every <script> and modulepreload in the served shell carries THIS response's nonce — miss one
  and the app (or its service worker registration) quietly fails to start;
* the header names that same nonce, with 'strict-dynamic', so a tag appended by anything else
  is refused — the point of the policy;
* a fresh nonce per response, never one baked into the file;
* worker-src 'self' — under a nonce policy 'self' in script-src is ignored, so without it the
  PWA stops installing with no error anywhere;
* worker-src blob: — the Map view's MapLibre draws its tiles in a blob: worker; refused, the
  map shows no tiles at all;
* static/index.html on disk is untouched (the bundle integrity check hashes it).
"""

import re

from fullfinity.engine.api.web import APP_BUILD_PATH, _serve_app_shell, app_shell_csp
from fullfinity.engine.testing import TestCase


def _nonce_of(response):
    policy = response.headers["Content-Security-Policy"]
    match = re.search(r"'nonce-([^']+)'", policy)
    assert match, policy
    return match.group(1), policy


class AppShellCspTest(TestCase):
    async def test_every_script_carries_the_response_nonce(self):
        response = _serve_app_shell()
        nonce, policy = _nonce_of(response)
        html = response.body.decode()

        scripts = re.findall(r"<script\b[^>]*>", html, re.IGNORECASE)
        self.assertTrue(scripts, "the built shell has no script tags — was static/ built?")
        for tag in scripts:
            self.assertIn(f'nonce="{nonce}"', tag)
        for tag in re.findall(r"<link\b[^>]*modulepreload[^>]*>", html, re.IGNORECASE):
            self.assertIn(f'nonce="{nonce}"', tag)

        self.assertIn("'strict-dynamic'", policy)
        self.assertIn("worker-src 'self' blob:", policy)
        self.assertIn("object-src 'none'", policy)
        self.assertIn("frame-ancestors 'self'", policy)
        self.assertEqual(policy, app_shell_csp(nonce))
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")

    async def test_a_fresh_nonce_per_response(self):
        first, _ = _nonce_of(_serve_app_shell())
        second, _ = _nonce_of(_serve_app_shell())
        self.assertNotEqual(first, second)
        self.assertGreaterEqual(len(first), 22)

    async def test_the_file_on_disk_is_not_modified(self):
        before = (APP_BUILD_PATH / "index.html").read_bytes()
        _serve_app_shell()
        self.assertEqual((APP_BUILD_PATH / "index.html").read_bytes(), before)
        self.assertNotIn(b"nonce=", before)
