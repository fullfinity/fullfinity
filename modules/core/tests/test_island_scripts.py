# SPDX-License-Identifier: Apache-2.0
"""A public page loads a module's script up front only when that script runs code of its own.

A `components.js` whose top level only registers islands (or fills another island's slot) is
loaded on demand: the framework imports it the first time the page draws one of its islands.
Every other script is a `<script>` on every page, as before. Getting this wrong in one direction
costs a download; in the other it silently stops a module's code from running — so the reader
is conservative, and these tests pin both its rules and which first-party scripts it lets wait.

Run: ./fullfinity-server -c config.yaml test --module core -k test_island_scripts
"""

import glob
import os
import tempfile

from fullfinity.engine import island_scripts
from fullfinity.engine.testing import TestCase


def _profile(source):
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(source)
    try:
        return island_scripts.script_profile(fh.name)
    finally:
        os.unlink(fh.name)


ISLAND_ONLY = """
import { registry, html, useState } from '/core/static/src/js/framework.js';
const { toast, t } = window.fullfinity;
const ICON = html`<svg viewBox="0 0 24 24"></svg>`;
const LIMITS = { max: 10 };
const SEED = Math.random().toString(36);
const label = (n) => `${n} items`;
function Panel({ id }) {
  const [open, setOpen] = useState(false);
  document.title = 'x';   // inside a function: runs when it renders, not when the file loads
  return html`<div>${open ? t("Open") : t("Closed")}</div>`;
}
registry.component('Panel', Panel);
registry.component("Second", function Second() {
  return html`${[1, 2].map((x) => html`<i>${x}</i>` /* it's fine */)}`;
});
"""


class TestTheReader(TestCase):
    def test_a_script_that_only_registers_islands_waits(self):
        profile = _profile(ISLAND_ONLY)
        self.assertFalse(profile["page_wide"])
        self.assertEqual(profile["islands"], ["Panel", "Second"])

    def test_code_at_the_top_level_keeps_it_on_every_page(self):
        for line in (
            "document.addEventListener('click', () => {});",
            "(function () { window.x = 1; })();",
            "window.shopCompare = { add() {} };",
            "if (document.readyState === 'loading') { start(); }",
            "registry.store('cart', {});",
            "const unsubscribe = bus.on('x', () => {});",
            "const ready = (() => setup())();",
        ):
            self.assertTrue(_profile(ISLAND_ONLY + "\n" + line + "\n")["page_wide"], line)

    def test_an_island_named_by_a_variable_keeps_it_on_every_page(self):
        # Nothing on a page could be matched to it, so it would never load.
        self.assertTrue(_profile(ISLAND_ONLY + "\nregistry.component(NAME, Panel);\n")["page_wide"])

    def test_importing_another_file_keeps_it_on_every_page(self):
        # The imported file may register islands this reader never sees.
        self.assertTrue(_profile("import './product-card.js';\n" + ISLAND_ONLY)["page_wide"])

    def test_a_patch_keeps_it_on_every_page(self):
        # A patch misses islands mounted before it, so it must not arrive late.
        self.assertTrue(_profile(ISLAND_ONLY + "\nconst p = () => patch('Cart', (C) => C);\n")["page_wide"])

    def test_a_slot_names_its_host(self):
        profile = _profile("import { registry } from '/core/static/src/js/framework.js';\n"
                           "function Buttons() { return null; }\n"
                           "registry.slot('LoginForm:altActions', Buttons, { priority: 10 });\n")
        self.assertFalse(profile["page_wide"])
        self.assertEqual(profile["hosts"], ["LoginForm"])

    def test_source_it_cannot_read_keeps_it_on_every_page(self):
        self.assertTrue(_profile(ISLAND_ONLY + "\nconst broken = 'unterminated;\n")["page_wide"])

    def test_islands_it_looks_up_are_recorded(self):
        profile = _profile(ISLAND_ONLY.replace("return html`<div>", "const A = registry.component('Altcha');\n  return html`<div>"))
        self.assertEqual(profile["uses"], ["Altcha"])


class TestWhatThePageLoads(TestCase):
    def test_a_page_wide_script_takes_what_it_looks_up_with_it(self):
        """`website` renders `core`'s Altcha inside its contact form: nothing on a page asks for
        Altcha by itself, so core loads up front with website."""
        from fullfinity.engine.module_registry import get_module_frontend_scripts

        page_wide, on_demand = get_module_frontend_scripts({"core", "website", "surveys"})
        modules = [url.split("/")[1] for url in page_wide]
        self.assertIn("core", modules)
        self.assertIn("website", modules)
        self.assertEqual([e["url"].split("/")[1] for e in on_demand], ["surveys"])

    def test_first_party_scripts_that_wait(self):
        """Pinned, so a change in what loads on demand is reviewed rather than discovered: a
        module leaving this list now runs on every page; one joining it must only register
        islands and slots."""
        waits = set()
        for path in glob.glob("fullfinity/modules/*/static/src/js/components.js") + \
                glob.glob("fullfinity/enterprise/*/static/src/js/components.js"):
            if not island_scripts.script_profile(path)["page_wide"]:
                waits.add(path.split("/")[-5])
        self.assertEqual(sorted(waits), sorted({
            "appointments", "campaign_website", "core", "elearning", "events", "helpdesk",
            "portal", "sso", "subscriptions", "surveys",
        }))
