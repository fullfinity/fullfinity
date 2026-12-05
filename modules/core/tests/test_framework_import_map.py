# SPDX-License-Identifier: Apache-2.0
"""The browser framework is always fetched by a version-stamped address.

Module scripts carry a version stamp; the framework they import used to be fetched by its bare
path, which a browser or CDN may keep for hours. After an update a returning visitor got the new
portal script with the old framework, the browser refused the script for an export the old copy
lacked ("does not provide an export named 'confirm'"), and the portal's buttons did nothing —
silently. Every page now loads the framework through `framework_script_tags()`: an import map
that sends the bare import paths to their stamped files, and the tag on that same stamped url.
"""
import glob
import json
import os
import re

from fullfinity.engine.module_registry import (
    FRAMEWORK_IMPORTS, FRAMEWORK_SCRIPT, FRAMEWORK_STYLESHEET, framework_script_tags)
from fullfinity.engine.testing import TestCase

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
_ABSOLUTE_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*)['"](/[^'"]+)['"]""")


def _sources(*patterns):
    for pattern in patterns:
        for path in glob.glob(os.path.join(ROOT, pattern), recursive=True):
            if "/tests/" not in path and "/node_modules/" not in path and "/dist/" not in path:
                yield path


class TestFrameworkImportMap(TestCase):
    def test_the_tag_and_the_map_name_one_stamped_url(self):
        html = framework_script_tags()
        mapped = json.loads(re.search(r'<script type="importmap">(.*?)</script>', html).group(1))["imports"]
        self.assertEqual(set(mapped), set(FRAMEWORK_IMPORTS))
        self.assertIn("?v=", mapped[FRAMEWORK_SCRIPT])
        # One copy of the framework: the tag loads exactly the url imports resolve to.
        self.assertIn(f'<script type="module" src="{mapped[FRAMEWORK_SCRIPT]}"></script>', html)
        self.assertLess(html.index("importmap"), html.index('type="module"'))

    def test_the_framework_brings_its_stylesheet(self):
        # The skeleton placeholders the framework draws are styled by its stylesheet. A page not
        # built on the base template (a kiosk, a customer display) gets it only through these tags,
        # and without it every skeleton is an invisible zero-height box — nothing raises.
        html = framework_script_tags()
        link = re.search(r'<link rel="stylesheet" href="([^"]+)">', html)
        self.assertIsNotNone(link, "framework_script_tags() no longer links the framework stylesheet")
        self.assertTrue(link.group(1).startswith(FRAMEWORK_STYLESHEET + "?v="),
                        f"the framework stylesheet is missing or unstamped: {link.group(1)}")

    def test_every_absolute_import_is_in_the_map(self):
        offenders = []
        for path in _sources("fullfinity/modules/*/static/**/*.js", "fullfinity/enterprise/*/static/**/*.js",
                             "custom/*/static/**/*.js"):
            with open(path, encoding="utf-8", errors="ignore") as fh:
                for specifier in _ABSOLUTE_IMPORT.findall(fh.read()):
                    if specifier not in FRAMEWORK_IMPORTS:
                        offenders.append(f"{os.path.relpath(path, ROOT)} imports {specifier}")
        self.assertEqual(offenders, [], "these import a path the import map does not stamp, so a "
                         "cache can serve an old copy after an update; add it to FRAMEWORK_IMPORTS:\n  "
                         + "\n  ".join(offenders))

    def test_no_page_loads_the_framework_by_its_bare_address(self):
        bare = f'src="{FRAMEWORK_SCRIPT}"'
        offenders = []
        for path in _sources("fullfinity/**/*.py", "fullfinity/**/*.jinja", "fullfinity/**/*.html",
                             "custom/**/*.py", "custom/**/*.jinja"):
            with open(path, encoding="utf-8", errors="ignore") as fh:
                if bare in fh.read():
                    offenders.append(os.path.relpath(path, ROOT))
        self.assertEqual(offenders, [], "these load the framework by its bare address; use "
                         "`{{ framework_scripts() }}` in a template or framework_script_tags() in Python:\n  "
                         + "\n  ".join(offenders))
