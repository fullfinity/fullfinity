# SPDX-License-Identifier: Apache-2.0
"""A mega menu's content must be editable, and reachable from the editor that offers it.

The feature shipped whole except for the parts a person touches. The markup rendered, the
model carried the fields and every header variant drew the dropdown — but the schema
described only a heading, so the columns, links and featured panel were frozen at whatever
shipped; nothing ever wrote `mega_menu_settings`; and the picker that chooses a mega menu
queried the wrong category, so it listed the four page-header layouts and none of the ten
mega menus. Each half looked complete from the other side, which is why it survived.

Run: ./fullfinity-server -c config.yaml test --module website -k mega_menu
"""

import glob
import os

import yaml

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

_MODULES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_IDENTIFIERS = ("mega_menu_columns", "mega_menu_cards")


def _shipped(identifier):
    """The base module's YAML record for one mega menu."""
    path = os.path.join(_MODULES, "website", "templates", "section_templates.yaml")
    for record in yaml.safe_load(open(path, encoding="utf-8")) or []:
        if record.get("identifier") == identifier:
            return record
    raise AssertionError(f"{identifier} is no longer shipped by the base module")


def _field(schema, field_id):
    return next((f for f in schema if f.get("id") == field_id), None)


class TestMegaMenuContentIsDescribed(TestCase):
    """The schema has to describe the CONTENT, not just the heading above it.

    A repeater is the only shape that can: the columns are a list, and each column's links
    are a list inside it. Without the nested level the links are unreachable, which is what
    "needs a nested repeater" in the section-fields audit meant.
    """

    def test_columns_are_a_repeater_whose_links_are_a_repeater(self):
        schema = _shipped("mega_menu_columns")["schema"]
        columns = _field(schema, "columns")
        self.assertIsNotNone(columns, "the link columns are not editable at all")
        self.assertEqual(columns["type"], "repeater")

        links = _field(columns.get("fields") or [], "links")
        self.assertIsNotNone(
            links,
            "a column's links have no control — the editor can add a column but never put "
            "anything in it, which is the half-fix a flat repeater produces",
        )
        self.assertEqual(links["type"], "repeater")
        for name in ("label", "url"):
            self.assertIsNotNone(
                _field(links.get("fields") or [], name),
                f"a link has no {name} control",
            )

    def test_cards_are_a_repeater(self):
        schema = _shipped("mega_menu_cards")["schema"]
        cards = _field(schema, "cards")
        self.assertIsNotNone(cards, "the cards are not editable at all")
        self.assertEqual(cards["type"], "repeater")
        for name in ("title", "url", "icon"):
            self.assertIsNotNone(_field(cards.get("fields") or [], name))

    def test_the_featured_panel_is_flat_scalar_keys(self):
        """Settings are addressed by a flat id — `values[field.id]` — so a nested object is
        unreachable by any control. Every other section stores scalars flat and arrays in a
        repeater; the featured panel was the one place that nested, so it had no editor."""
        record = _shipped("mega_menu_columns")
        schema, defaults = record["schema"], record["default_settings"]
        self.assertNotIn(
            "featured", defaults,
            "the featured panel is still a nested object, so no control can address it",
        )
        for name in ("featured_show", "featured_title", "featured_button_url"):
            self.assertIsNotNone(_field(schema, name), f"{name} has no control")
            self.assertIn(name, defaults, f"{name} is offered but ships no value")


class TestEveryThemeInheritsTheMegaMenuSettings(TestCase):
    """A theme overrides the MARKUP; the settings vocabulary stays the base's.

    Three themes had copy-pasted the two-field schema. That is what opts a record out of
    inheritance permanently, so building the real schema in the base would have reached the
    base alone and left every theme with the frozen version.
    """

    def test_no_theme_declares_its_own_mega_menu_schema_or_defaults(self):
        offenders = []
        for path in sorted(glob.glob(os.path.join(_MODULES, "website_*", "templates", "section_templates.yaml"))):
            module = os.path.basename(os.path.dirname(os.path.dirname(path)))
            for record in yaml.safe_load(open(path, encoding="utf-8")) or []:
                if record.get("identifier") not in _IDENTIFIERS:
                    continue
                for half in ("schema", "default_settings"):
                    if record.get(half):
                        offenders.append(f"{module} > {record['identifier']} > {half}")
        self.assertFalse(
            offenders,
            "a theme declares its own mega-menu settings, which opts it out of inheritance "
            f"for good: {sorted(offenders)}. Ship the markup only — the base owns the "
            "vocabulary, and a divergent copy is the drift `schema_inherited` exists to stop.",
        )

    async def test_installed_theme_records_carry_the_base_schema(self):
        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        base_module = await Module.filter(identifier="website").first()
        if not base_module:
            self.skipTest("base website module not installed")

        # The product's themes, as the static check above scans: a site built in `custom/` may
        # design its own mega menu, vocabulary included.
        from fullfinity.modules.website.tests._shipped import shipped_section_templates

        shipped = await shipped_section_templates()
        stale = []
        for identifier in _IDENTIFIERS:
            base = await Template.filter(
                identifier=identifier, source_module=base_module.id
            ).first()
            if not base:
                continue
            for record in (r for r in shipped if r.identifier == identifier):
                if record.source_module_id == base_module.id:
                    continue
                if record.schema != base.schema:
                    stale.append(record.identifier)
        self.assertFalse(
            stale,
            f"installed theme copies still carry a different mega-menu schema: {sorted(set(stale))} "
            "— their editor offers different controls from the base's",
        )


class TestAdoptBaseMegaMenuSettings(TestCase):
    """Fixture for the ledger's `adopt_base_mega_menu_settings`.

    Removing the duplicated YAML fixes new installs only. An existing database still holds a
    record flagged as declaring its own settings, and that flag is what the refresh checks —
    so without this the themes keep the frozen two-field schema forever.
    """

    async def _themed_copy(self, module_identifier="website_crisp_theme"):
        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        module = await Module.filter(identifier=module_identifier).first()
        if not module:
            self.skipTest(f"{module_identifier} not installed in this run")
        vals = dict(
            name="Mega Menu - Columns",
            template="<div>{{ settings.heading }}</div>",
            schema=[{"type": "text", "id": "heading", "label": "Heading (optional)"}],
            default_settings={"columns": []},
            schema_inherited=False,
            defaults_inherited=False,
        )
        # The theme SHIPS this identifier once it is installed, and
        # (identifier, source_module) is unique — so creating a second one raised
        # UniqueViolationError in a full-suite run while passing scoped, where the theme
        # is absent and the test skips. Put the stale state on the record that actually
        # exists instead of inventing a duplicate.
        existing = await Template.filter(
            identifier="mega_menu_columns", source_module=module.id
        ).first()
        if existing:
            await existing.update(**vals)
            return Template, await Template.filter(id=existing.id).first()

        created = await Template.create(
            identifier="mega_menu_columns", source_module=module.id, **vals
        )
        return Template, created[0]

    async def test_flips_a_declared_copy_back_to_inheriting(self):
        from fullfinity.modules.website.migrations import adopt_base_mega_menu_settings

        Template, record = await self._themed_copy()
        self.assertFalse(record.schema_inherited, "fixture did not model the stale state")

        await adopt_base_mega_menu_settings(self.env)

        reloaded = await Template.filter(id=record.id).first()
        self.assertTrue(
            reloaded.schema_inherited and reloaded.defaults_inherited,
            "the stale copy still counts as self-declared, so the base's real schema will "
            "never reach it and the mega menu stays uneditable on every existing site",
        )

    async def test_leaves_a_third_party_theme_alone(self):
        """`declares its own schema` is exactly what a legitimate third-party theme does, so
        the migration keys on the modules we shipped the copy in, not on the symptom."""
        from fullfinity.modules.website.migrations import adopt_base_mega_menu_settings

        Template = get_model("WebsiteSectionTemplate")
        created = await Template.create(
            identifier="mega_menu_columns",
            name="Mega Menu - Columns (3rd party)",
            template="<div></div>",
            schema=[{"type": "text", "id": "heading", "label": "Their heading"}],
            default_settings={"columns": [{"title": "Theirs"}]},
            source_module=None,
        )
        await adopt_base_mega_menu_settings(self.env)

        reloaded = await Template.filter(id=created[0].id).first()
        self.assertFalse(
            reloaded.schema_inherited,
            "a third-party theme's deliberate mega-menu schema was handed back to "
            "inheritance, which would overwrite it from the base on the next write",
        )

    async def test_is_a_no_op_when_replayed(self):
        from fullfinity.modules.website.migrations import adopt_base_mega_menu_settings

        await adopt_base_mega_menu_settings(self.env)
        await adopt_base_mega_menu_settings(self.env)


class TestMegaMenuRenders(TestCase):
    """What the visitor gets: the active theme's markup, filled with the item's content.

    Resolution is from the IDENTIFIER, not the stored record. Menu items were the last place
    still rendering the record they were handed, so a site that switched theme kept rendering
    the old theme's mega menu — the same defect page sections and chrome had already been
    fixed for, one surface behind.
    """

    def _context(self, theme_module_id=None):
        from datetime import datetime

        return {
            "tv": {},
            "theme_variables": {},
            "nav_items": [],
            "now": datetime(2026, 1, 1),
            "website_name": "",
            "website_logo": "",
            "is_authenticated": False,
            "user_display_name": "",
            "user_menu_items": [],
            "request": None,
            "_theme_module_id": theme_module_id,
        }

    async def _render(self, record, settings, theme_module_id=None):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        controller = WebControllerWebsite()
        return await controller._render_mega_menu_section(
            record, settings, self._context(theme_module_id)
        )

    async def _base_record(self, identifier="mega_menu_columns"):
        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        base_module = await Module.filter(identifier="website").first()
        if not base_module:
            self.skipTest("base website module not installed")
        record = await Template.filter(
            identifier=identifier, source_module=base_module.id
        ).first()
        if not record:
            self.skipTest(f"{identifier} not installed")
        return record

    async def test_an_untouched_mega_menu_renders_the_sample_it_stored(self):
        """A menu item stores the mega menu's sample text when the mega menu is chosen (see
        `WebsiteMenuItem`), so an untouched one renders it — and no later theme changes it."""
        record = await self._base_record()
        html = await self._render(record, dict(record.default_settings or {}))
        for expected in ("Products", "Analytics", "Resources"):
            self.assertIn(
                expected, html,
                f"a mega menu with no saved settings did not render {expected!r} — the "
                "dropdown opens empty on every menu nobody has edited",
            )

    async def test_saved_settings_win_over_the_shipped_defaults(self):
        record = await self._base_record()
        html = await self._render(
            record, {"columns": [{"title": "My Column", "links": [{"label": "My Link", "url": "/x"}]}]}
        )
        self.assertIn("My Column", html)
        self.assertIn("My Link", html)
        self.assertNotIn(
            "Analytics", html,
            "the shipped columns rendered alongside the owner's — defaults must be replaced "
            "by a saved value, not merged into it",
        )

    async def test_the_featured_panel_is_driven_by_its_flat_keys(self):
        record = await self._base_record()
        sample = dict(record.default_settings or {})
        shown = await self._render(record, {**sample, "featured_title": "Panel On"})
        self.assertIn("Panel On", shown)

        hidden = await self._render(record, {**sample, "featured_show": False})
        self.assertNotIn(
            "What's New", hidden,
            "clearing the featured toggle left the panel rendering — the control does nothing",
        )

    async def test_resolves_the_active_themes_markup_not_the_stored_record(self):
        """The override is built here rather than borrowed from a shipped theme, so this
        tests the resolution RULE and not which themes a given run happens to install."""
        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        stand_in = await Module.filter(identifier__neq="website").first()
        if not stand_in:
            self.skipTest("no second module installed to stand in for a theme")

        await Template.create(
            identifier="mega_menu_columns",
            name="Mega Menu - Columns",
            template='<div class="themed-override">THEMED MARKUP</div>',
            source_module=stand_in.id,
        )

        base = await self._base_record()
        # Handed the BASE record, but rendering for a site running that "theme".
        themed = await self._render(base, {}, theme_module_id=stand_in.id)
        self.assertIn(
            "THEMED MARKUP", themed,
            "the stored record's markup was rendered instead of the active theme's — a site "
            "that switches theme keeps the old theme's mega menu until someone re-picks it",
        )

        # And with no theme in force it still falls back to the base's own markup.
        plain = await self._render(base, dict(base.default_settings or {}))
        self.assertNotIn("THEMED MARKUP", plain)
        self.assertIn("Products", plain)

    async def test_several_menu_items_each_carry_their_own_mega_menu(self):
        """Content belongs to the MENU ITEM, not the template.

        So a site has as many mega menus as it has top-level items, and two of them may share
        one layout while showing entirely different links. Storing the content on the template
        instead would have made "Products" and "Solutions" the same dropdown — which is the
        shape this would regress into if anything ever cached a render per template.
        """
        record = await self._base_record()
        products = await self._render(record, {"columns": [{"title": "Products Menu"}]})
        solutions = await self._render(record, {"columns": [{"title": "Solutions Menu"}]})

        self.assertIn("Products Menu", products)
        self.assertNotIn("Solutions Menu", products)
        self.assertIn("Solutions Menu", solutions)
        self.assertNotIn("Products Menu", solutions)

    async def test_an_icon_renders_as_a_bootstrap_class(self):
        """Icons are stored as the bare name (`box`) and the markup adds `bi bi-`, which is
        how every other section does it — so the editor's icon preview and the page agree."""
        record = await self._base_record()
        html = await self._render(record, {"columns": [{"title": "C", "icon": "box"}]})
        self.assertIn("bi bi-box", html)
