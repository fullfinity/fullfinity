# SPDX-License-Identifier: Apache-2.0
"""A release's label: what it changes, now that from 1.0 the version only says when.

`release-version --write` records it in the release (engine/release_label.py); the release notes,
the hub's Releases list, Deploy's updater and the App Store read that file (fullfinity-core#272).
Pinned here: each class comes from the same facts the version gate reads, the notes open with a
plain line a non-developer can act on, and a behaviour change is counted only from shipped code.
"""
import os
import subprocess
import tempfile
from unittest import mock

from fullfinity.engine import release_label, version_gate
from fullfinity.engine.testing import TestCase


_RENAME = ("sales", {"id": 3, "action": "rename", "model": "SaleOrder", "from": "commitment_date",
                     "to": "promised_date"})


class TestTheLabelsClass(TestCase):
    async def _label(self, demanded, removed=()):
        async def demand(repo_root, prev_tag):
            return demanded, "sales"

        with mock.patch.object(version_gate, "demanded_bump", demand), \
                mock.patch.object(release_label, "_new_ledger_entries", lambda *a: [_RENAME]), \
                mock.patch.object(release_label, "removed_api", lambda *a: list(removed)), \
                mock.patch.object(release_label, "_breaking_changes", lambda *a: ["sales: a rename"]), \
                mock.patch.object(release_label, "_behaviour_changes", lambda *a: []):
            return await release_label.build_label("/nowhere", "v1.0.0", "1.1.0")

    async def test_a_break_lists_the_words_a_module_would_contain(self):
        label = await self._label(version_gate.MAJOR, removed=[("Model", "fetch_everything")])
        self.assertEqual(label["changed_names"], ["commitment_date", "fetch_everything"])
        self.assertEqual((await self._label(version_gate.MINOR))["changed_names"], [])

    async def test_each_name_carries_the_model_it_lives_on(self):
        # The App Store's scan before a release counts a field's name only in a file that also
        # names its model; an engine API name stands alone (fullfinity-core#327).
        anchor = ("website", {"id": 10, "action": "remove_anchor", "model": "WebsiteTheme",
                              "anchor": "assets"})
        table = ("crm", {"id": 4, "action": "delete_model", "table": "crm_old"})
        found = release_label.changed_names_in([_RENAME, anchor, table], [("Model", "fetch_everything")])
        self.assertEqual([(n["name"], n["model"]) for n in found],
                         [("assets", "WebsiteTheme"), ("commitment_date", "SaleOrder"),
                          ("crm_old", None), ("fetch_everything", None)])
        self.assertIn("commitment_date", found[1]["change"])
        self.assertIn("promised_date", found[1]["change"])
        label = await self._label(version_gate.MAJOR)
        self.assertEqual([n["name"] for n in label["changed_names_in"]], label["changed_names"])

    async def test_a_name_dropped_from_the_engine_api_needs_attention(self):
        # No ledger records it, and the database is unchanged: still a break for a module's code.
        label = await self._label(version_gate.NONE, removed=[("fullfinity.engine.base", "old_helper")])
        self.assertEqual(label["class"], "breaking")
        self.assertIn("old_helper", label["why"])
        self.assertIn("old_helper", label["changed_names"])

    async def test_each_bump_names_its_class(self):
        self.assertEqual((await self._label(version_gate.NONE))["class"], "fix")
        self.assertEqual((await self._label(version_gate.PATCH))["class"], "fix")
        self.assertEqual((await self._label(version_gate.MINOR))["class"], "feature")
        breaking = await self._label(version_gate.MAJOR)
        self.assertEqual(breaking["class"], "breaking")
        self.assertEqual(breaking["breaking_changes"], ["sales: a rename"])
        self.assertTrue(breaking["database_changes"])

    async def test_a_fix_changes_no_database(self):
        self.assertFalse((await self._label(version_gate.NONE))["database_changes"])


class TestTheNotesOpenWithIt(TestCase):
    async def test_each_class_reads_as_a_plain_line(self):
        for label_class, words in (("fix", "Fixes only"), ("feature", "New features"),
                                   ("breaking", "Needs attention")):
            line = release_label.summary({"class": label_class, "behaviour_changes": []})
            self.assertTrue(line.startswith(words), line)
            self.assertNotIn("behaviour", line)

    async def test_a_behaviour_change_asks_custom_code_to_be_rechecked(self):
        line = release_label.summary({"class": "fix", "behaviour_changes": ["x now returns y"]})
        self.assertIn("re-check", line)

    async def test_no_label_says_nothing(self):
        self.assertEqual(release_label.summary(None), "")


class TestOnlyShippedCodeChangesBehaviour(TestCase):
    async def test_a_trailer_in_custom_code_does_not_label_the_release(self):
        with tempfile.TemporaryDirectory() as root:
            git = lambda *a: subprocess.run(["git", "-C", root, *a], check=True, capture_output=True)

            def commit(path, message):
                full = os.path.join(root, path)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "a") as fh:
                    fh.write("x\n")
                git("add", "-A")
                git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", message)

            git("init", "-q")
            commit("README", "start")
            git("tag", "v1.0.0")
            commit("custom/hosting/a.py", "Internal\n\nBehaviour-change: our hosting answers differently.")
            commit("fullfinity/modules/sales/a.py", "Shipped\n\nBehaviour-change: totals round per line.")
            found = release_label._behaviour_changes(root, "v1.0.0")
        self.assertEqual(found, ["totals round per line."])


class TestTheEngineApiIsReadFromSource(TestCase):
    async def test_exports_and_public_methods(self):
        source = ("__all__ = ['get_model', 'Q']\n"
                  "class Model:\n"
                  "    _verbose_name = 'x'\n"
                  "    flag = 1\n"
                  "    def filter(self): pass\n"
                  "    async def create(cls): pass\n"
                  "    def _private(self): pass\n")
        self.assertEqual(release_label.api_names("base.py", None, source), {"get_model", "Q"})
        self.assertEqual(release_label.api_names("models.py", "Model", source),
                         {"flag", "filter", "create"})
        self.assertEqual(release_label.api_names("x.py", None, "def ("), set())

    async def test_the_surface_it_reads_exists(self):
        # A file or class moved without this list following would compare an empty set to the
        # previous release's names and call every one of them removed.
        for path, class_name in release_label.API_SURFACE:
            with open(path, encoding="utf-8") as fh:
                self.assertTrue(release_label.api_names(path, class_name, fh.read()),
                                f"{path} {class_name or '__all__'} offers no names")
