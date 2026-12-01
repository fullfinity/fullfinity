# SPDX-License-Identifier: Apache-2.0
"""Guard: a template never links one of our stylesheets or plain scripts by a bare url.

An unversioned asset url is cached by whatever sits in front of the site — the browser, and
on a hosted site a CDN — for its whole max-age. A deploy that fixes a rule therefore keeps
rendering the broken one for hours, and nothing anywhere reports it: a hovered button on the
public site stayed white on white after its fix had shipped, because the base template
linked `bootstrap-theme-bridge.css` with no version while the theme CSS beside it had one.

So every `<link href>` and classic `<script src>` to a module's `static/` goes through the
`|asset` filter, which appends a version that changes with the file. `type="module"` scripts
are exempt: other modules import those by their bare path, and an ES module's identity IS
its url, so versioning the tag alone would load a second copy of the framework.
"""

import pathlib
import re

from fullfinity.engine.jinja_filters import install_display_filters
from fullfinity.engine.testing import TestCase
from jinja2 import Environment

REPO = pathlib.Path(__file__).resolve().parents[4]
SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

_BARE_LINK = re.compile(r"""<link\b[^>]*\bhref=["']/[\w-]+/static/[^"'{]*["']""", re.I)
_SCRIPT = re.compile(r"""<script\b[^>]*\bsrc=["']/[\w-]+/static/[^"'{]*["'][^>]*>""", re.I)


class TestStaticAssetsAreVersioned(TestCase):
    async def test_no_template_links_a_bare_static_url(self):
        offenders = []
        for root in SCAN_ROOTS:
            for path in sorted((REPO / root).rglob("*.jinja")):
                rel = path.relative_to(REPO)
                if "node_modules" in rel.parts:
                    continue
                for number, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
                    if _BARE_LINK.search(line):
                        offenders.append(f"{rel}:{number}")
                    for tag in _SCRIPT.findall(line):
                        if 'type="module"' not in tag and "type='module'" not in tag:
                            offenders.append(f"{rel}:{number}")
        self.assertEqual(
            offenders, [],
            "link these through |asset — `href=\"{{ '/mod/static/x.css'|asset }}\"` — so a "
            "changed file is fetched again instead of served stale from a cache",
        )

    async def test_asset_filter_versions_a_real_file(self):
        env = install_display_filters(Environment())
        url = env.from_string("{{ '/core/static/src/css/bootstrap-theme-bridge.css'|asset }}").render()
        self.assertTrue(
            re.fullmatch(r"/core/static/src/css/bootstrap-theme-bridge\.css\?v=[0-9a-f]+", url), url
        )
