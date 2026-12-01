# SPDX-License-Identifier: Apache-2.0
"""A module asset URL must be MOUNTABLE and PRESENT — both fail silently in the browser.

`/<module>/static/<subdir>/<file>` resolves only if two independent things agree: the subdir is
in that module's manifest `static_paths` (that list, and nothing else, is what gets mounted) and
the file is on disk. Nothing at runtime checks either one. A wrong URL raises no exception, fails
no test, and writes no log line — it is a 404 in the console and a grey box on the page, found
only when a human happens to look.

Three shipped instances, all invisible until someone opened DevTools:

  * a hero image renamed `hero-building.jpg` -> `hero_building.jpg` while all nine references
    (section templates, demo pages, and a test pinning the string) kept the old spelling;
  * `campaign_website` shipping `static/src/js/components.js` without declaring `src`, so the
    <script> tag the framework emits for it 404'd on every website page and its newsletter
    signup island never hydrated;
  * a `themes/<identifier>` asset base under the website module for a theme with no
    theme_module — a directory that has never existed and that `website` never mounted.

The second one is the reason the rule belongs in code rather than in a review checklist: the URL
is EMITTED by `get_module_frontend_js`, which consults only the file's presence on disk, while
the mount consults only the manifest. One question, two answers, and they drifted.
"""

import os

import yaml

from fullfinity.engine.manifest_gate import check_static_assets
from fullfinity.engine.testing import TestCase


def _module(tmp, identifier, static_paths=None, files=(), text_files=()):
    """Write a minimal module on disk: a manifest, some static files, some referencing text."""
    module_dir = os.path.join(tmp, identifier)
    os.makedirs(module_dir, exist_ok=True)
    manifest = {"name": identifier, "identifier": identifier,
                "category": "module_category_tools"}
    if static_paths is not None:
        manifest["static_paths"] = static_paths
    with open(os.path.join(module_dir, "manifest.yaml"), "w") as fh:
        yaml.safe_dump(manifest, fh)
    for rel in files:
        path = os.path.join(module_dir, "static", rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").write("/* asset */")
    for rel, body in text_files:
        path = os.path.join(module_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").write(body)
    return module_dir


class StaticAssetGateTest(TestCase):
    def _tmp(self):
        import shutil
        import tempfile

        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        return tmp

    def test_components_js_without_declared_src_is_reported(self):
        """The exact `campaign_website` bug: an island the framework emits but nothing mounts."""
        tmp = self._tmp()
        dirs = {"island": _module(tmp, "island", static_paths=None,
                                  files=["src/js/components.js"])}
        violations = check_static_assets(dirs)
        assert len(violations) == 1, violations
        assert "components.js" in violations[0]
        assert "static_paths" in violations[0]

    def test_components_js_with_declared_src_is_clean(self):
        tmp = self._tmp()
        dirs = {"island": _module(tmp, "island", static_paths=["src"],
                                  files=["src/js/components.js"])}
        assert check_static_assets(dirs) == []

    def test_missing_asset_file_is_reported(self):
        """The exact hero-image bug: the file was renamed, the references were not."""
        tmp = self._tmp()
        dirs = {"site": _module(
            tmp, "site", static_paths=["images"], files=["images/hero_building.jpg"],
            text_files=[("templates/page.jinja",
                         '<img src="/site/static/images/hero-building.jpg">')],
        )}
        violations = check_static_assets(dirs)
        assert len(violations) == 1, violations
        assert "hero-building.jpg" in violations[0]
        assert "does not exist" in violations[0]

    def test_present_asset_file_is_clean(self):
        tmp = self._tmp()
        dirs = {"site": _module(
            tmp, "site", static_paths=["images"], files=["images/hero-building.jpg"],
            text_files=[("templates/page.jinja",
                         '<img src="/site/static/images/hero-building.jpg">')],
        )}
        assert check_static_assets(dirs) == []

    def test_undeclared_subdir_is_reported(self):
        """The exact theme-base bug: a URL under a directory no manifest ever mounted."""
        tmp = self._tmp()
        dirs = {"site": _module(
            tmp, "site", static_paths=["images"],
            text_files=[("routes/web.py", 'base = "/site/static/themes/dawn"')],
        )}
        violations = check_static_assets(dirs)
        assert len(violations) == 1, violations
        assert "'themes' is not in site's manifest static_paths" in violations[0]

    def test_cross_module_reference_is_checked_against_the_owning_manifest(self):
        """A URL is mounted by the module that OWNS it, not the one that writes it."""
        tmp = self._tmp()
        dirs = {
            "site": _module(tmp, "site", static_paths=["images"],
                            files=["images/logo.png"]),
            "addon": _module(tmp, "addon", static_paths=[],
                             text_files=[("templates/a.jinja",
                                          '<img src="/site/static/images/logo.png">')]),
        }
        assert check_static_assets(dirs) == []

    def test_interpolated_tail_is_not_treated_as_a_filename(self):
        """`/m/static/src/{name}.css` resolves at runtime — only the subdir is checkable."""
        tmp = self._tmp()
        dirs = {"site": _module(
            tmp, "site", static_paths=["src"],
            text_files=[("routes/web.py", 'url = f"/site/static/src/{theme}/style.css"')],
        )}
        assert check_static_assets(dirs) == []

    def test_unknown_first_segment_is_ignored(self):
        """Some other route shaped like an asset URL is not a module asset URL."""
        tmp = self._tmp()
        dirs = {"site": _module(
            tmp, "site", static_paths=["images"],
            text_files=[("routes/web.py", 'url = "/notamodule/static/images/x.png"')],
        )}
        assert check_static_assets(dirs) == []

    def test_only_module_scopes_the_scan(self):
        tmp = self._tmp()
        dirs = {
            "clean": _module(tmp, "clean", static_paths=["src"],
                             files=["src/js/components.js"]),
            "broken": _module(tmp, "broken", static_paths=None,
                              files=["src/js/components.js"]),
        }
        assert check_static_assets(dirs, only_module="clean") == []
        assert len(check_static_assets(dirs, only_module="broken")) == 1

    def test_prose_in_a_comment_does_not_trip_the_gate(self):
        """A comment explaining a broken path must not itself be reported as one."""
        tmp = self._tmp()
        dirs = {"site": _module(
            tmp, "site", static_paths=["images"],
            text_files=[("routes/web.py",
                         '# there used to be a /site/static/themes/<id> base here\n'
                         'url = "/site/static/images/logo.png"')],
            files=["images/logo.png"],
        )}
        assert check_static_assets(dirs) == []

    def test_a_url_in_an_embedded_html_docstring_is_still_checked(self):
        """Route modules serve real HTML from triple-quoted blocks — do not blind the gate."""
        tmp = self._tmp()
        dirs = {"site": _module(
            tmp, "site", static_paths=["src"],
            text_files=[("routes/web.py",
                         'PAGE = """<script src="/site/static/src/js/components.js"></script>"""')],
        )}
        violations = check_static_assets(dirs)
        assert len(violations) == 1, violations
        assert "does not exist" in violations[0]

    def test_the_tree_is_clean(self):
        """The product tree itself passes — this is the ratchet."""
        from fullfinity.engine.module_registry import module_roots

        dirs = {}
        for root in module_roots():
            if not os.path.isdir(root):
                continue
            for module_id in os.listdir(root):
                path = os.path.join(root, module_id)
                if os.path.isfile(os.path.join(path, "manifest.yaml")):
                    dirs.setdefault(module_id, path)
        violations = check_static_assets(dirs)
        assert violations == [], "\n".join(violations)
