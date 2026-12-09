# SPDX-License-Identifier: Apache-2.0
"""Static files say how long they may be kept, and web fonts come from the site itself.

PageSpeed on fullfinity.com named both: every stylesheet and script was kept four hours (the
server said nothing, so Cloudflare's default applied), and the Google Fonts stylesheet held up the
first paint behind two extra hosts.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_static_cache_and_fonts
"""
import os
import shutil
from unittest import mock

import httpx

from fullfinity.engine import web_fonts
from fullfinity.engine.static_cache import BRIEFLY, FOREVER, cache_control
from fullfinity.engine.testing import TestCase

_REAL_CLIENT = httpx.AsyncClient

CSS = ("@font-face { font-family: 'Geist'; src: url(https://fonts.gstatic.com/s/geist/v5/abcDEF_12-x.woff2) "
       "format('woff2'); }")


class _Request:
    def __init__(self, query):
        self.url = mock.Mock(query=query)


class TestStaticCacheLifetimes(TestCase):
    def test_a_versioned_address_is_kept_for_a_year_and_a_bare_one_briefly(self):
        self.assertEqual(cache_control("/core/static/src/css/bootstrap.min.css", b"v=0388738aaf"), FOREVER)
        self.assertEqual(cache_control("/core/static/src/js/framework.js", b""), BRIEFLY)
        # A build file's name carries its hash, but only where the directory says so.
        self.assertEqual(cache_control("/assets/index-3f9a1c2b.js", b"", hashed_names=True), FOREVER)
        self.assertEqual(cache_control("/static/fullfinity-wordmark.svg", b""), BRIEFLY)
        self.assertEqual(cache_control("/x.css", b"lang=en&v=12"), FOREVER)
        self.assertEqual(cache_control("/x.css", b"nov=12"), BRIEFLY)


class TestFontsFromTheSite(TestCase):
    async def setUp(self):
        await super().setUp()
        web_fonts._css.clear()
        self.store = web_fonts._store()
        shutil.rmtree(self.store, ignore_errors=True)
        self.fetched = []

        def handler(request):
            self.fetched.append(str(request.url))
            if request.url.host == "fonts.googleapis.com":
                return httpx.Response(200, text=CSS)
            return httpx.Response(200, content=b"wOF2 font bytes")
        patcher = mock.patch.object(web_fonts.httpx, "AsyncClient",
                                    lambda **kw: _REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: shutil.rmtree(self.store, ignore_errors=True))

    async def test_the_stylesheet_points_at_the_site_and_is_fetched_once(self):
        request = _Request("family=Geist:wght@400;500;600;700&display=swap")
        first = await web_fonts.font_stylesheet(request)
        second = await web_fonts.font_stylesheet(request)
        self.assertIn(b"url(/fonts/s/geist/v5/abcDEF_12-x.woff2)", first.body)
        self.assertNotIn(b"gstatic", first.body)
        self.assertEqual(first.body, second.body)
        self.assertEqual(len(self.fetched), 1, "Google was asked again for a stylesheet already kept")

    async def test_a_font_file_is_fetched_once_and_kept_for_a_year(self):
        first = await web_fonts.font_file("geist/v5/abcDEF_12-x.woff2")
        await web_fonts.font_file("geist/v5/abcDEF_12-x.woff2")
        self.assertEqual((first.body, first.headers["cache-control"]), (b"wOF2 font bytes", FOREVER))
        self.assertEqual(self.fetched, ["https://fonts.gstatic.com/s/geist/v5/abcDEF_12-x.woff2"])

    async def test_it_fetches_nothing_but_google_font_requests(self):
        for query in ("family=Geist&url=https://evil.test", "family=Geist;drop", "display=swap", ""):
            self.assertEqual((await web_fonts.font_stylesheet(_Request(query))).status_code, 400, query)
        for path in ("../../etc/passwd", "geist/v5/x.js", "evil.test/v1/x.woff2/../y"):
            self.assertEqual((await web_fonts.font_file(path)).status_code, 404, path)
        self.assertEqual(self.fetched, [])

    async def test_without_google_the_page_falls_back_to_googles_own_stylesheet(self):
        def down(request):
            raise httpx.ConnectError("offline")
        with mock.patch.object(web_fonts.httpx, "AsyncClient",
                               lambda **kw: _REAL_CLIENT(transport=httpx.MockTransport(down), **kw)):
            response = await web_fonts.font_stylesheet(_Request("family=Geist&display=swap"))
        self.assertIn(b'@import url("https://fonts.googleapis.com/css2?family=Geist&display=swap")', response.body)


class TestNoPageLinksGoogleFontsDirectly(TestCase):
    """Every page takes its fonts from this server (engine/web_fonts.py), never from Google.

    A direct link is silent: the page still renders, only slower — a render-blocking round trip
    to two more hosts before any text shows (measured at over a second on the app's first
    visit) — and every visitor's address goes to a third party. The public pages were moved
    to /fonts/css2 and the app shell was not, which is why this scans every page source.
    """

    GOOGLE = ("fonts.googleapis.com", "fonts.gstatic.com")

    def test_no_shipped_page_source_links_google_fonts(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
        sources = [os.path.join(root, "app", "index.html")]
        for top in ("fullfinity", "custom"):
            for dirpath, _dirs, files in os.walk(os.path.join(root, top)):
                if "/tests" in dirpath or "node_modules" in dirpath:
                    continue
                sources += [os.path.join(dirpath, f) for f in files if f.endswith((".jinja", ".html"))]
        offenders = []
        for path in sources:
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
            if any(host in text for host in self.GOOGLE):
                offenders.append(os.path.relpath(path, root))
        self.assertEqual(
            offenders, [],
            "These pages link Google Fonts directly; link /fonts/css2?<the same query> instead "
            "(engine/web_fonts.py serves it from this server): " + ", ".join(offenders),
        )
