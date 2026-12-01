# SPDX-License-Identifier: Apache-2.0
"""
Industry presets and the first-run setup screen they drive.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_industry_preset

What is pinned here, and why each one is a test rather than a comment:

- Every shipped preset names only real APPS, and every setting it saves is declared by one of
  those apps (or what they depend on). A preset that names a typo'd setting would install
  everything and quietly skip the setting — the screen promised a business set up for its
  industry and delivered one that is not. Nothing raises at runtime, because a setting whose
  app the administrator unticked is skipped on purpose; so the shipped data is checked here.
- A setting may not be an install toggle for an APP: apps are chosen on the screen, and a
  toggle would install one the administrator unticked.
- The screen is administrator-only, and finishing or skipping it clears the pending flag the
  profile reads — so it appears exactly once.
"""
import os
import re

from fullfinity.engine.base import get_model, env_ctx, AccessError, UserError, ValidationError
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.first_run import (
    any_app_installed,
    mark_setup_pending,
    read_setup_state,
    setup_pending,
)


class TestIndustryPreset(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()

    async def setUp(self):
        await super().setUp()
        self.act_as(self.admin)

    # ------------------------------------------------------------------ shipped data

    async def _modules(self):
        modules = await get_model("Module").filter().all()
        return {m.identifier: m for m in modules}

    def _closure(self, apps, modules):
        seen, todo = set(), list(apps)
        while todo:
            ident = todo.pop()
            if ident in seen or ident not in modules:
                continue
            seen.add(ident)
            todo.extend(modules[ident].dependencies or [])
        return seen

    def _setting_declaration(self, key, module):
        """The source of `key`'s declaration on Configuration within `module`, or None."""
        models_dir = os.path.join(module.path or "", "models")
        if not os.path.isdir(models_dir):
            return None
        pattern = re.compile(rf"^\s+{re.escape(key)}\s*=\s*\w+\(", re.M)
        for name in sorted(os.listdir(models_dir)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(models_dir, name), encoding="utf-8") as fh:
                source = fh.read()
            if 'Configuration"' not in source:
                continue
            match = pattern.search(source)
            if match:
                # The declaration up to the next field — enough to read its keywords.
                rest = source[match.start():]
                following = re.search(r"\n\s+[a-z_0-9]+\s*=\s*\w+\(", rest[1:])
                return rest[: following.start() + 1] if following else rest
        return None

    async def test_shipped_presets_name_apps_and_their_own_settings(self):
        presets = await get_model("IndustryPreset").filter().all()
        self.assertGreaterEqual(len(presets), 6, "core ships the starting set of industries")
        modules = await self._modules()

        for preset in presets:
            self.assertTrue(preset.apps, f"{preset.identifier} installs nothing")
            for app in preset.apps:
                self.assertIn(app, modules, f"{preset.identifier}: no module {app}")
                self.assertTrue(modules[app].application, f"{preset.identifier}: {app} is not an app")

            closure = self._closure(preset.apps, modules)
            for key in (preset.settings or {}):
                declaration = None
                for ident in closure:
                    declaration = self._setting_declaration(key, modules[ident])
                    if declaration:
                        break
                self.assertIsNotNone(
                    declaration,
                    f"{preset.identifier}: setting {key} is not declared on Configuration by "
                    f"any of its apps or what they depend on",
                )
                toggle = re.search(r'installs_app="([a-z_0-9]+)"', declaration)
                if toggle:
                    target = modules.get(toggle.group(1))
                    self.assertFalse(
                        target is not None and target.application,
                        f"{preset.identifier}: {key} installs the app {toggle.group(1)} — list "
                        f"the app in `apps` instead, so the screen shows it and it can be unticked",
                    )

    async def test_a_preset_lists_only_apps(self):
        IndustryPreset = get_model("IndustryPreset")
        with self.assertRaises(ValidationError):
            await IndustryPreset.create(name="Nope", apps=["no_such_module"])
        # `portal` is a module but not an app a user opens: it installs with what needs it.
        with self.assertRaises(ValidationError):
            await IndustryPreset.create(name="Nope", apps=["portal"])
        with self.assertRaises(ValidationError):
            await IndustryPreset.create(name="Nope", apps=["boards"], settings=["not", "a", "map"])
        created = await IndustryPreset.create(name="Kanban Shop", apps=["boards"])
        self.assertEqual(created[0].apps, ["boards"])

    # ------------------------------------------------------------------ the screen

    async def test_setup_state_describes_the_screen(self):
        await mark_setup_pending("industry_preset_services")
        state = await get_model("IndustryPreset").setup_state()
        # Pending only while no app is installed — false in a suite that installs apps.
        self.assertEqual(state["pending"], not await any_app_installed())
        self.assertEqual(state["preselect"], "industry_preset_services")
        identifiers = {p["identifier"] for p in state["presets"]}
        self.assertIn("industry_preset_manufacturing", identifiers)
        apps = {a["identifier"]: a for a in state["apps"]}
        # Only launcher apps are offered, never the modules they pull in.
        self.assertIn("sales", apps)
        self.assertNotIn("product", apps)
        self.assertNotIn("portal", apps)
        self.assertTrue(apps["quality"]["enterprise"])
        self.assertFalse(apps["sales"]["enterprise"])
        self.assertTrue(state["countries"])

    async def test_only_an_administrator_may_use_it(self):
        IndustryPreset = get_model("IndustryPreset")
        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await IndustryPreset.setup_state()
            with self.assertRaises(AccessError):
                await IndustryPreset.apply_setup(presets=[], apps=[])
            with self.assertRaises(AccessError):
                await IndustryPreset.skip_setup()

    async def test_skipping_clears_the_pending_flag(self):
        await mark_setup_pending()
        self.assertTrue((await read_setup_state())["pending"])
        await get_model("IndustryPreset").skip_setup()
        self.assertFalse(await setup_pending())
        self.assertTrue((await read_setup_state()).get("skipped"))

    async def test_apply_sets_country_saves_settings_and_records_the_industry(self):
        await mark_setup_pending()
        IndustryPreset = get_model("IndustryPreset")
        # A preset whose app is already installed, so the test needs no install: what is
        # checked is the country, the settings save and the record of what was chosen.
        await IndustryPreset.create(
            name="Test Industry", identifier="test_industry_preset",
            apps=["boards"], settings={"session_timeout": 240},
        )
        country = await self._country_without_a_localization_package()
        result = await IndustryPreset.apply_setup(
            presets=["test_industry_preset"], apps=[], country=country.id,
        )
        self.assertEqual(result["type"], "app_reload")

        company = await get_model("Company").filter(id=env_ctx.get().company_id).first()
        self.assertEqual(company.country_id, country.id)
        self.assertEqual(await get_model("Configuration").get_config("session_timeout"), 240)
        state = await read_setup_state()
        self.assertFalse(state["pending"])
        self.assertEqual(state["industries"], ["test_industry_preset"])
        self.assertFalse(await setup_pending())

    async def _country_without_a_localization_package(self):
        """A country to move the company to that installs nothing.

        With accounting installed, a company's new country makes it adopt that country's
        `l10n_<alpha-2>` package — installing it. A real install inside a test rebuilds the
        process-wide caches the savepoint cannot undo (it used to be Germany here, and it
        silently broke a dozen later tests in other modules), so it is refused; this test
        is about the country, the settings and the record, not the package."""
        shipped = {
            m.identifier for m in await get_model("Module").filter(identifier__startswith="l10n_").all()
        }
        company = await get_model("Company").filter(id=env_ctx.get().company_id).first()
        for country in await get_model("Country").filter().order_by("id ASC").all():
            alpha_2 = country.iso_alpha_2()
            if alpha_2 and country.id != company.country_id and f"l10n_{alpha_2.lower()}" not in shipped:
                return country
        self.fail("every country ships a localization package")

    async def test_apply_refuses_what_is_not_an_app(self):
        IndustryPreset = get_model("IndustryPreset")
        with self.assertRaises(UserError):
            await IndustryPreset.apply_setup(presets=[], apps=["portal"])
        with self.assertRaises(UserError):
            await IndustryPreset.apply_setup(presets=[], apps=["no_such_module"])
        with self.assertRaises(UserError):
            await IndustryPreset.apply_setup(presets=["no_such_preset"], apps=[])

    async def test_an_installed_app_means_setup_is_answered(self):
        # The screen asks which apps the business runs on. Once any app is installed — by this
        # screen, from Apps or from the command line — that is answered, so a database a script
        # built with its apps (the help screenshots, `--install` at creation) never shows it,
        # demo data or not. A database with only what every database carries still does.
        await mark_setup_pending()
        apps = await get_model("Module").filter(application=True, state="Installed").count()
        self.assertEqual(await setup_pending(), apps == 0)
        self.assertEqual(await any_app_installed(), apps > 0)
