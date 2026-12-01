# SPDX-License-Identifier: Apache-2.0
"""A signed-out visitor sent to sign in comes back to the page they asked for.

Every reader of ``?next=`` accepts only a local path (an absolute URL could be an open redirect),
so the redirect must carry the path. It carried the full URL — thrown away after sign-in, so the
visitor landed on the default page, and behind a proxy it even named the wrong scheme. Nothing
raised: the sign-in simply went somewhere else.
"""
from types import SimpleNamespace

from fullfinity.engine.middleware import login_redirect_url
from fullfinity.engine.testing import TestCase


def _request(path, query=""):
    return SimpleNamespace(url=SimpleNamespace(path=path, query=query))


class TestLoginRedirectNext(TestCase):
    def test_next_is_the_local_path_with_its_query(self):
        url = login_redirect_url(_request("/portal/partner/apply", "plan=x&y=1"), "/login")
        self.assertEqual(url, "/login?next=%2Fportal%2Fpartner%2Fapply%3Fplan%3Dx%26y%3D1")
        self.assertNotIn("http", url)

    def test_the_sso_reader_accepts_what_it_is_given(self):
        from urllib.parse import parse_qs, urlsplit
        from fullfinity.modules.sso.routes.sso import _safe_next

        url = login_redirect_url(_request("/portal/organization/3/partner"), "/login")
        nxt = parse_qs(urlsplit(url).query)["next"][0]
        self.assertEqual(_safe_next(nxt), "/portal/organization/3/partner")


class TestOneSignInRedirect(TestCase):
    """There were FOUR copies of this redirect — the middleware, the app-wide exception handler,
    Fullfinity ID's authorize endpoint and MCP's — and fixing one left the other three sending
    the full URL. They are one function now; this keeps a fifth from being written."""

    def test_nothing_builds_next_from_the_full_url(self):
        import re
        from pathlib import Path

        root = Path(__file__).resolve().parents[4]
        pattern = re.compile(r"next=.*str\(\s*request\.url\s*\)|quote\(\s*str\(\s*request\.url\s*\)")
        offenders = []
        for base in ("fullfinity", "custom"):
            for path in (root / base).rglob("*.py"):
                if "tests" in path.parts or ".claude" in path.parts:
                    continue
                for n, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
                    if pattern.search(line):
                        offenders.append(f"{path.relative_to(root)}:{n}")
        self.assertEqual(offenders, [], "use engine.middleware.login_redirect_url(request, login_url)")
