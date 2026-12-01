# SPDX-License-Identifier: Apache-2.0
"""A theme that ships only markup inherits the base's DEFAULTS, not just its schema.

Inheritance-on-omission already existed for `schema`, and it was the right idea: themes used
to copy-paste ~30 schemas each and 40 of ~90 pairs had drifted. But it covered only half of
what a section is. `default_settings` is where the base footer's Product / Company / Support
columns actually live, so a theme shipping markup with no defaults produced a section that
was fully configurable and completely empty — a footer style named "Columns", with no
columns, on a page that looked broken but raised nothing.

The first attempt at fixing that symptom resolved a fallback at RENDER time instead, which
was worse: it made the key always present, so it overwrote the three columns every other
theme legitimately ships. Defaults belong where the schema already came from.

Run: ./fullfinity-server -c config.yaml test --module website -k section_defaults
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestSectionDefaultsInherit(TestCase):
    async def _base_and_theme(self, identifier="footer"):
        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        base_module = await Module.filter(identifier="website").first()
        if not base_module:
            self.skipTest("base website module not installed")
        base = await Template.filter(
            identifier=identifier, source_module=base_module.id
        ).first()
        if not base:
            self.skipTest(f"no base '{identifier}' template installed")
        return Template, base

    async def test_an_omitted_default_settings_is_filled_from_the_base(self):
        Template, base = await self._base_and_theme()
        if not base.default_settings:
            self.skipTest("base footer ships no defaults, so there is nothing to inherit")

        created = await Template.create(
            identifier="footer",
            name="Footer — Themed",
            template="<footer>{{ settings.company_name }}</footer>",
            source_module=None,
        )
        self.assertEqual(
            created[0].default_settings, base.default_settings,
            "a theme template that ships no defaults rendered with none — the base's own "
            "shipped content (a footer's link columns, a hero's copy) never reaches it, so "
            "the section is configurable and empty",
        )

    async def test_a_theme_that_declares_its_own_defaults_keeps_them(self):
        Template, _base = await self._base_and_theme()
        mine = {"company_name": "Only mine"}
        created = await Template.create(
            identifier="footer",
            name="Footer — Opinionated",
            template="<footer></footer>",
            default_settings=mine,
            source_module=None,
        )
        self.assertEqual(
            created[0].default_settings, mine,
            "declared defaults were overwritten by the base's — a theme must be able to "
            "ship its own content",
        )

    async def test_the_base_record_inherits_nothing(self):
        """Guards against the base being rewritten from itself, which would be a no-op today
        and a silent loop the moment resolution changes."""
        Template, base = await self._base_and_theme()
        before = base.default_settings
        await Template.update([base], name=base.name)
        reloaded = await Template.filter(id=base.id).first()
        self.assertEqual(reloaded.default_settings, before)


class TestBackfillInheritedSectionDefaults(TestCase):
    """Fixture for the ledger's `backfill_inherited_section_defaults`.

    Inheriting on create fixes new installs only. A database installed before that keeps a
    record with empty defaults forever — which is the case a person actually hits, because
    their site already exists.
    """

    async def _inheriting_record(self, defaults):
        Template = get_model("WebsiteSectionTemplate")
        created = await Template.create(
            identifier="footer",
            name="Footer — Themed",
            template="<footer></footer>",
            default_settings=defaults,
            source_module=None,
        )
        # Model the pre-fix state directly: inheriting, with nothing filled in.
        await Template.update(created, schema_inherited=True, default_settings=defaults)
        return created[0]

    async def test_fills_an_inheriting_record_that_has_none(self):
        from fullfinity.modules.website.migrations import backfill_inherited_section_defaults

        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        base_module = await Module.filter(identifier="website").first()
        base = await Template.filter(identifier="footer", source_module=base_module.id).first()
        if not base or not base.default_settings:
            self.skipTest("base footer ships no defaults")

        record = await self._inheriting_record({})
        await backfill_inherited_section_defaults(self.env)

        reloaded = await Template.filter(id=record.id).first()
        self.assertEqual(
            reloaded.default_settings, base.default_settings,
            "an existing inheriting record was left with no defaults — its sections keep "
            "rendering empty on every site installed before the fix",
        )

    async def test_never_overwrites_defaults_a_record_already_has(self):
        from fullfinity.modules.website.migrations import backfill_inherited_section_defaults

        mine = {"company_name": "Kept"}
        record = await self._inheriting_record(mine)
        await backfill_inherited_section_defaults(self.env)

        Template = get_model("WebsiteSectionTemplate")
        reloaded = await Template.filter(id=record.id).first()
        self.assertEqual(reloaded.default_settings, mine)

    async def test_is_a_no_op_when_replayed(self):
        """Runs once per database via the id clock, and a fresh install has nothing to
        repair — so it must do nothing rather than fail."""
        from fullfinity.modules.website.migrations import backfill_inherited_section_defaults

        await backfill_inherited_section_defaults(self.env)
        await backfill_inherited_section_defaults(self.env)


class TestBoxyShipsNoDefaultsOfItsOwn(TestCase):
    """The theme this was found on. It ships 30 templates and declares neither schema nor
    defaults for any of them, which is the intended lazy path — so it is also the proof that
    the lazy path now produces a complete section rather than an empty one."""

    async def test_every_boxy_template_resolves_defaults_where_the_base_has_them(self):
        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        boxy = await Module.filter(identifier="website_boxy_theme").first()
        if not boxy:
            self.skipTest("Boxy theme not installed in this run")
        base_module = await Module.filter(identifier="website").first()

        empty = []
        for record in await Template.filter(source_module=boxy.id).all():
            base = await Template.filter(
                identifier=record.identifier, source_module=base_module.id
            ).first()
            if base and base.default_settings and not record.default_settings:
                empty.append(record.identifier)
        self.assertFalse(
            empty,
            f"{len(empty)} Boxy template(s) have no defaults while the base ships some: "
            f"{sorted(empty)[:10]} — they render as empty sections",
        )


class TestResyncInheritedSectionDefaults(TestCase):
    """Fixture for the ledger's `resync_inherited_section_defaults`.

    Inheritance fills omitted defaults once, while they are empty — so correcting the base's
    own shipped content reaches new installs only. The correction that needed carrying: the
    base footer used our brand name as the customer's placeholder company, so a fresh site's
    public footer read "Fullfinity" rather than a neutral placeholder.
    """

    async def test_replaces_a_stale_inherited_copy(self):
        from fullfinity.modules.website.migrations import resync_inherited_section_defaults

        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        base_module = await Module.filter(identifier="website").first()
        base = await Template.filter(identifier="footer", source_module=base_module.id).first()
        if not base or not base.default_settings:
            self.skipTest("base footer ships no defaults")

        created = await Template.create(
            identifier="footer",
            name="Footer — Themed",
            template="<footer></footer>",
            source_module=None,
        )
        # The stale state: inherited at install time, base content corrected since.
        await Template.update(
            created, schema_inherited=True, default_settings={"company_name": "Old Brand"}
        )

        await resync_inherited_section_defaults(self.env)

        reloaded = await Template.filter(id=created[0].id).first()
        self.assertEqual(
            reloaded.default_settings, base.default_settings,
            "an inherited copy kept content the base has since corrected — every existing "
            "site would keep it, and only new installs would be right",
        )

    async def test_leaves_a_theme_that_declares_its_own_defaults_alone(self):
        """`schema_inherited` is the discriminator: a theme declaring its own schema declares
        its own defaults too, and its content is not ours to overwrite."""
        from fullfinity.modules.website.migrations import resync_inherited_section_defaults

        Template = get_model("WebsiteSectionTemplate")
        mine = {"company_name": "Deliberate Choice"}
        created = await Template.create(
            identifier="footer",
            name="Footer — Opinionated",
            template="<footer></footer>",
            default_settings=mine,
            source_module=None,
        )
        await Template.update(created, schema_inherited=False, default_settings=mine)

        await resync_inherited_section_defaults(self.env)

        reloaded = await Template.filter(id=created[0].id).first()
        self.assertEqual(reloaded.default_settings, mine)

    async def test_is_a_no_op_when_already_in_step(self):
        from fullfinity.modules.website.migrations import resync_inherited_section_defaults

        await resync_inherited_section_defaults(self.env)
        await resync_inherited_section_defaults(self.env)


class TestNoShippedContentUsesOurOwnBrand(TestCase):
    """A customer's site is their brand, not ours.

    The base footer shipped `company_name: Fullfinity`, so a fresh non-demo install put our
    name — and "© Fullfinity" — in the customer's own public footer. Two of four themes had
    independently written a neutral placeholder instead, which is drift rather than a fix.
    Placeholder content is now neutral everywhere, and this keeps it that way.
    """

    async def test_no_section_template_ships_our_brand_as_placeholder_content(self):
        # The product's templates. Our own fullfinity.com theme (`custom/`) names Fullfinity
        # on purpose — it is that brand's site — and a customer's own module never would.
        from fullfinity.modules.website.tests._shipped import shipped_section_templates

        offenders = []
        for record in await shipped_section_templates():
            blob = str(record.default_settings or {})
            if "fullfinity" in blob.lower():
                offenders.append(record.identifier)
        self.assertFalse(
            offenders,
            f"these templates ship our own brand as a customer's placeholder content: "
            f"{sorted(set(offenders))}. A fresh site would publish it as the customer's own "
            f"company name — use a neutral placeholder.",
        )


class TestInheritedDefaultsStayInStep(TestCase):
    """The reason `defaults_inherited` exists: an inherited copy must not freeze.

    `schema_inherited` already works this way, and the two are inherited together — so
    without the matching flag the halves of one mechanism would behave differently: structure
    would stay current across upgrades while content froze at install time. Correcting the
    base's own shipped content would then reach new installs only, and every existing site
    would silently keep the old copy with no way to tell it from a deliberate choice.
    """

    async def _inheriting(self):
        Template = get_model("WebsiteSectionTemplate")
        created = await Template.create(
            identifier="footer",
            name="Footer — Themed",
            template="<footer></footer>",
            source_module=None,
        )
        return Template, created[0]

    async def test_inheriting_a_default_sets_the_flag(self):
        _Template, record = await self._inheriting()
        self.assertTrue(
            record.defaults_inherited,
            "defaults were copied from the base without recording that they were inherited — "
            "the copy is then indistinguishable from a theme's own content and can never be "
            "brought up to date",
        )

    async def test_a_correction_to_base_content_reaches_an_inheriting_theme(self):
        Template, record = await self._inheriting()
        Module = get_model("Module")
        base_module = await Module.filter(identifier="website").first()
        base = await Template.filter(identifier="footer", source_module=base_module.id).first()

        corrected = dict(base.default_settings or {})
        corrected["company_name"] = "Corrected Placeholder"
        await Template.update([base], default_settings=corrected)

        # Any subsequent write to the inheriting record re-resolves it, which is what a
        # module re-import does on upgrade.
        await Template.update([record], name=record.name)

        reloaded = await Template.filter(id=record.id).first()
        self.assertEqual(
            reloaded.default_settings.get("company_name"), "Corrected Placeholder",
            "an inheriting theme kept content the base has since corrected",
        )

    async def test_declaring_defaults_opts_out_permanently(self):
        """The risk this flag carries is a standing overwrite, so the opt-out has to be
        real: writing defaults clears the flag, and the sync never touches them again."""
        Template, record = await self._inheriting()
        mine = {"company_name": "Mine"}
        await Template.update([record], default_settings=mine)

        reloaded = await Template.filter(id=record.id).first()
        self.assertFalse(reloaded.defaults_inherited, "declaring defaults left the flag set")

        await Template.update([reloaded], name=reloaded.name)
        again = await Template.filter(id=record.id).first()
        self.assertEqual(
            again.default_settings, mine,
            "a theme's declared defaults were overwritten by the base's on a later write",
        )


class TestBaseChangePushesToInheritors(TestCase):
    """Correcting the base's content must reach inheriting themes without touching them.

    Re-resolving a theme's record only happens when something WRITES that record, and a
    module re-import does not rewrite an entry whose YAML is unchanged. So pulling from the
    theme side left a correction sitting in the base indefinitely — the theme had no reason
    to be rewritten. Pushing from the base is the direction that reliably fires, because the
    base record is the one whose YAML actually changed.
    """

    async def _base(self):
        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        base_module = await Module.filter(identifier="website").first()
        base = await Template.filter(identifier="footer", source_module=base_module.id).first()
        if not base or not base.default_settings:
            self.skipTest("base footer ships no defaults")
        return Template, base

    async def test_an_inheritor_is_updated_without_being_written_itself(self):
        Template, base = await self._base()
        created = await Template.create(
            identifier="footer", name="Footer — Themed",
            template="<footer></footer>", source_module=None,
        )
        self.assertTrue(created[0].defaults_inherited)

        corrected = dict(base.default_settings)
        corrected["company_name"] = "Pushed Placeholder"
        await Template.update([base], default_settings=corrected)

        reloaded = await Template.filter(id=created[0].id).first()
        self.assertEqual(
            reloaded.default_settings.get("company_name"), "Pushed Placeholder",
            "a correction to the base did not reach an inheriting theme — it would sit "
            "there until that theme's own YAML happened to change",
        )

    async def test_a_theme_with_its_own_defaults_is_not_pushed_to(self):
        Template, base = await self._base()
        mine = {"company_name": "Mine"}
        created = await Template.create(
            identifier="footer", name="Footer — Opinionated",
            template="<footer></footer>", default_settings=mine, source_module=None,
        )

        corrected = dict(base.default_settings)
        corrected["company_name"] = "Should Not Appear"
        await Template.update([base], default_settings=corrected)

        reloaded = await Template.filter(id=created[0].id).first()
        self.assertEqual(
            reloaded.default_settings, mine,
            "a push from the base overwrote a theme's declared content",
        )
