# SPDX-License-Identifier: Apache-2.0
"""A reworded seed record reaches every database where nobody edited it — and only there.

`apply_once` records (email templates, email blocks, onboarding steps) used to be skipped on
update, so a shipped rewording reached fresh installs alone. Each module now carries a
generated `shipped_revisions.json` of every version it shipped (engine/shipped_revisions.py);
the loader brings a record still holding one of them to the current text.

Pinned here:
- every module's current declarations are listed in its file (else the NEXT rewording could
  never recognise today's text as ours — the regression is silent, so it is a test);
- what the loader stores fingerprints exactly as the file side computes it (a normalisation
  difference would make every record look edited, silently);
- the loader revises an unedited record, never an edited one, and moves the shipped
  translation of a revised name along with it.
"""

import json
import os
import shutil
import tempfile

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine import shipped_revisions as sr
from fullfinity.engine.testing import TestCase

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))))


def _module_dirs():
    from fullfinity.engine.schema_baseline import gate_module_universe

    _modules, dirs = gate_module_universe()
    return sorted({os.path.realpath(os.path.join(_REPO, d)) for d in dirs.values()})


class TestShippedRevisionsInSync(TestCase):
    async def test_every_module_lists_what_it_ships_today(self):
        revisable = sr.revisable_types(env_ctx.get())
        self.assertIn("EmailTemplate", revisable)
        problems = [p for d in _module_dirs() for p in sr.missing_versions(d, revisable)]
        self.assertEqual(
            problems, [],
            "A revisable seed record's current text is not in its module's shipped_revisions.json, "
            "so a database holding it could never be revised past it. Run "
            "`./fullfinity-server revisions`.",
        )

    async def test_a_freshly_installed_record_matches_its_shipped_fingerprint(self):
        """The database side and the file side hash the same text: what the loader stored for an
        untouched record IS its current version. Otherwise every record reads as edited."""
        revisable = sr.revisable_types(env_ctx.get())
        declared = {}  # (type, identifier) -> [version per declaring module]
        for d in _module_dirs():
            for data_type, by_id in sr.scan_module(d, revisable).items():
                for identifier, version in by_id.items():
                    declared.setdefault((data_type, identifier), []).append(version)
        checked = 0
        for (data_type, identifier), versions in declared.items():
            if len(versions) != 1:
                continue  # two modules declare it: whichever installed first wins
            record = await get_model(data_type).filter(identifier=identifier).include_archived().first()
            if record is None:
                continue  # its module is not installed in this run
            values = sr.values_of(record, revisable[data_type])
            self.assertTrue(
                sr.is_version(values, versions[0]),
                f"{data_type} {identifier}: the stored text does not fingerprint as declared",
            )
            checked += 1
        self.assertGreater(checked, 0)


class TestLoaderRevisesUneditedRecords(TestCase):
    async def setUp(self):
        self.root = tempfile.mkdtemp(prefix="shipped_rev_")
        self.addCleanup(shutil.rmtree, self.root, True)
        with open(os.path.join(self.root, "manifest.yaml"), "w") as handle:
            handle.write("name: Shipped Revision Probe\n")
        os.makedirs(os.path.join(self.root, "data"))
        os.makedirs(os.path.join(self.root, "templates"))
        self.module = await get_model("Module").filter(identifier="core").first()
        self.ident = "shipped_revision_probe_template"
        self.old = {"name": "Probe Template", "subject": "Old subject", "content": "<p>Old body</p>"}
        self.new = {"name": "Probe Template", "subject": "New subject", "content": "<p>New body</p>"}
        # The file side lists both versions, exactly as the generator would.
        old_version = sr.version_of(self.old, ("name", "subject", "content"))
        new_version = sr.version_of(self.new, ("name", "subject", "content"))
        self._write_revisions({"EmailTemplate": {self.ident: [old_version, new_version]}})
        self.path = self._write_seed(self.new)

    def _write_revisions(self, revisions):
        with open(os.path.join(self.root, sr.REVISIONS_FILE), "w") as handle:
            json.dump(revisions, handle)

    def _write_seed(self, values):
        with open(os.path.join(self.root, "templates", "probe.jinja"), "w") as handle:
            handle.write(values["content"])
        path = os.path.join(self.root, "data", "probe.yaml")
        with open(path, "w") as handle:
            handle.write(
                "- data_type: EmailTemplate\n"
                f"  identifier: {self.ident}\n"
                f"  name: {values['name']}\n"
                f"  subject: {values['subject']}\n"
                "  content: ../templates/probe.jinja\n"
                "  system: true\n"
                "  apply_once: true\n"
            )
        return path

    async def _import(self):
        await self.module.import_view(self.path, set(), [])
        return await get_model("EmailTemplate").filter(identifier=self.ident).first()

    async def test_a_record_holding_a_shipped_version_follows_the_current_one(self):
        await get_model("EmailTemplate").create(identifier=self.ident, system=True, **self.old)
        template = await self._import()
        self.assertEqual(template.subject, "New subject")
        self.assertEqual(template.content, "<p>New body</p>")

    async def test_an_edited_record_is_left_as_its_owner_made_it(self):
        await get_model("EmailTemplate").create(
            identifier=self.ident, system=True, **dict(self.old, subject="Our own subject")
        )
        template = await self._import()
        self.assertEqual(template.subject, "Our own subject")
        self.assertEqual(template.content, "<p>Old body</p>")

    async def test_a_record_with_no_history_on_record_is_left_alone(self):
        self._write_revisions({})
        await get_model("EmailTemplate").create(identifier=self.ident, system=True, **self.old)
        template = await self._import()
        self.assertEqual(template.subject, "Old subject")

    async def test_a_missing_record_is_still_created_from_the_file(self):
        template = await self._import()
        self.assertEqual(template.subject, "New subject")

    async def test_a_revised_name_carries_its_shipped_translation_not_a_written_one(self):
        """The catalogue's translation of the old name was filled by us, so it moves to the
        catalogue's translation of the new one; a translation someone wrote stays."""
        german = await get_model("Language").filter(code="de").include_archived().first()
        french = await get_model("Language").filter(code="fr").include_archived().first()
        if german is None or french is None:
            self.skipTest("de/fr languages are not seeded")
        self.new["name"] = "Probe Template Renamed"
        self._write_revisions({"EmailTemplate": {self.ident: [
            sr.version_of(self.old, ("name", "subject", "content")),
            sr.version_of(self.new, ("name", "subject", "content")),
        ]}})
        self.path = self._write_seed(self.new)
        Translation = get_model("Translation")
        for source, value in (("Probe Template", "Probevorlage"), ("Probe Template Renamed", "Umbenannte Probevorlage")):
            await Translation.create(language=german.id, key=source, source=source, value=value, module="core")
        await Translation.create(
            language=french.id, key="Probe Template", source="Probe Template", value="Modèle catalogue", module="core"
        )
        template = await get_model("EmailTemplate").create(identifier=self.ident, system=True, **self.old)
        await template.update(translations={"name": {"de": "Probevorlage", "fr": "Notre modèle"}})
        template = await self._import()
        self.assertEqual(template.name, "Probe Template Renamed")
        self.assertEqual(template.translations["name"], {"de": "Umbenannte Probevorlage", "fr": "Notre modèle"})
