# SPDX-License-Identifier: Apache-2.0
"""
Onboarding steps — model, derived completion, and per-user dismissal.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k test_onboarding

Covers the contract the frontend cards rely on: a step's completion is DERIVED live from
its declarative check (never stored), account-basics vs. per-app scoping, groups gating,
and that dismiss_step/dismiss_card/mark_tour_seen persist to User.onboarding_state.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, env_ctx


class TestOnboarding(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()

    async def setUp(self):
        await super().setUp()
        self.act_as(self.admin)
        # Start each test from a clean slate for this user.
        await self.admin.update(onboarding_state={})

    def _by_title(self, cards, title):
        for step in cards["steps"]:
            if step["title"] == title:
                return step
        return None

    async def test_onboarding_account_basics_seeded_and_scoped(self):
        """The seeded account-basics steps come back on the global card (app_id=None)."""
        OnboardingStep = get_model("OnboardingStep")
        cards = await OnboardingStep.get_cards()
        titles = {s["title"] for s in cards["steps"]}
        self.assertIn("Add your company logo", titles)
        self.assertIn("Invite a teammate", titles)
        # Every account-basics step has no owning app.
        self.assertTrue(all(s["app_id"] is None for s in cards["steps"]))

    async def test_onboarding_completion_is_derived_from_check(self):
        """Setting the checked data flips `done` — completion is computed, not stored."""
        OnboardingStep = get_model("OnboardingStep")
        Company = get_model("Company")

        company = await Company.filter().first()
        # Ensure the logo check starts unsatisfied.
        await company.update(image=None)
        cards = await OnboardingStep.get_cards()
        logo = self._by_title(cards, "Add your company logo")
        self.assertIsNotNone(logo)
        self.assertFalse(logo["done"], "logo step should be incomplete with no company image")

        # 1x1 png in the File field's expected `name;content_type;base64,data` form —
        # the check is Q(image__isnull=False), so any stored value satisfies it.
        await company.update(
            image="pixel.png;image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
        cards = await OnboardingStep.get_cards()
        logo = self._by_title(cards, "Add your company logo")
        self.assertTrue(logo["done"], "logo step should complete once the company has an image")

    async def test_onboarding_per_app_step_not_in_account_basics(self):
        """A step with an owning app shows on that app's card, never the account-basics one."""
        OnboardingStep = get_model("OnboardingStep")
        UiMenu = get_model("UiMenu")

        app = await UiMenu.create(name="Test App Root", sequence=1)
        step = await OnboardingStep.create(
            title="Do the app thing",
            app=app,
            sequence=10,
            check_model="Company",  # any company exists → done (irrelevant to scoping)
        )

        basics = await OnboardingStep.get_cards()
        self.assertIsNone(self._by_title(basics, "Do the app thing"))

        app_card = await OnboardingStep.get_cards(app_id=app.id)
        self.assertIsNotNone(self._by_title(app_card, "Do the app thing"))
        self.assertEqual(app_card["card"], f"app:{app.id}")

    async def test_onboarding_groups_gating_hides_step(self):
        """A step gated to a group the current user isn't in is hidden entirely."""
        OnboardingStep = get_model("OnboardingStep")
        Group = get_model("Group")

        # A fresh, member-less group the admin is not part of.
        gated_group = await Group.create(name="Onboarding Test Gate", identifier="onboarding_test_gate")
        step = await OnboardingStep.create(
            title="Gated step",
            sequence=99,
            check_model="Company",
        )
        await step.update(groups=[["link", gated_group.id]])

        cards = await OnboardingStep.get_cards()
        self.assertIsNone(
            self._by_title(cards, "Gated step"),
            "a step gated to a group the user lacks must not appear",
        )

    async def test_onboarding_get_progress_aggregates_sections(self):
        """get_progress groups all onboarding into sections with rolled-up counts: an
        Account Basics section first, one section per app, and top-level done/total that
        agree with the per-section counts (all visible steps summed)."""
        OnboardingStep = get_model("OnboardingStep")
        UiMenu = get_model("UiMenu")

        app = await UiMenu.create(name="Widget Test App", icon="Box", sequence=5)
        await OnboardingStep.create(
            title="App onboarding thing", app=app, sequence=10, check_model="Company",
        )

        progress = await OnboardingStep.get_progress()
        keys = [s["key"] for s in progress["sections"]]
        self.assertEqual(keys[0], "account_basics", "Account Basics sorts first")
        self.assertIn(f"app:{app.id}", keys)

        app_section = next(s for s in progress["sections"] if s["key"] == f"app:{app.id}")
        self.assertEqual(app_section["title"], "Widget Test App")
        self.assertEqual(app_section["icon"], "Box")
        self.assertEqual(app_section["total"], 1)
        self.assertEqual(app_section["done"], 1, "any company exists → the check is satisfied")

        # Top-level counts equal the sum of visible per-section counts.
        self.assertEqual(
            progress["total"], sum(s["total"] for s in progress["sections"]),
        )
        self.assertEqual(
            progress["done"], sum(s["done"] for s in progress["sections"]),
        )

    async def test_onboarding_get_progress_excludes_dismissed(self):
        """A dismissed section and a dismissed step drop out of the rolled-up counts."""
        OnboardingStep = get_model("OnboardingStep")

        before = await OnboardingStep.get_progress()
        basics = next(s for s in before["sections"] if s["key"] == "account_basics")
        self.assertGreater(basics["total"], 0)

        # Skip one step → section + top-level totals shrink by one.
        target = basics["steps"][0]
        await OnboardingStep.dismiss_step(target["id"])
        after_step = await OnboardingStep.get_progress()
        basics_after = next(s for s in after_step["sections"] if s["key"] == "account_basics")
        self.assertEqual(basics_after["total"], basics["total"] - 1)
        dismissed_step = next(s for s in basics_after["steps"] if s["id"] == target["id"])
        self.assertTrue(dismissed_step["dismissed"])

        # Dismiss the whole section → it reads dismissed and contributes 0 to the top-level.
        await OnboardingStep.dismiss_card("account_basics")
        after_card = await OnboardingStep.get_progress()
        basics_card = next(s for s in after_card["sections"] if s["key"] == "account_basics")
        self.assertTrue(basics_card["dismissed"])
        self.assertEqual(
            after_card["total"],
            sum(s["total"] for s in after_card["sections"] if not s["dismissed"]),
        )

    async def test_onboarding_hide_launcher_and_restore(self):
        """hide_launcher retires the floating launcher (get_progress.launcher_hidden flips);
        restore_onboarding brings it back."""
        OnboardingStep = get_model("OnboardingStep")

        self.assertFalse((await OnboardingStep.get_progress())["launcher_hidden"])

        await OnboardingStep.hide_launcher()
        self.assertTrue((await OnboardingStep.get_progress())["launcher_hidden"])

        await OnboardingStep.restore_onboarding()
        self.assertFalse((await OnboardingStep.get_progress())["launcher_hidden"])

    async def test_onboarding_dismiss_step_and_card_persist(self):
        """dismiss_step marks the step dismissed; dismiss_card hides the whole card."""
        OnboardingStep = get_model("OnboardingStep")
        User = get_model("User")

        cards = await OnboardingStep.get_cards()
        target = cards["steps"][0]

        await OnboardingStep.dismiss_step(target["id"])
        cards = await OnboardingStep.get_cards()
        dismissed = self._by_title(cards, target["title"])
        self.assertTrue(dismissed["dismissed"], "step should read back as dismissed")

        # Persisted on the user record, not just in-memory.
        fresh = await User.filter(id=self.admin.id).first()
        self.assertIn(target["id"], fresh.onboarding_state.get("dismissed_steps", []))

        await OnboardingStep.dismiss_card("account_basics")
        cards = await OnboardingStep.get_cards()
        self.assertTrue(cards["dismissed"])
        self.assertEqual(cards["steps"], [])

    async def test_onboarding_restore_brings_card_back(self):
        """restore_onboarding clears dismissed cards + steps so the card reappears."""
        OnboardingStep = get_model("OnboardingStep")

        await OnboardingStep.dismiss_card("account_basics")
        cards = await OnboardingStep.get_cards()
        self.assertTrue(cards["dismissed"])

        await OnboardingStep.restore_onboarding()
        cards = await OnboardingStep.get_cards()
        self.assertFalse(cards["dismissed"])
        self.assertGreater(len(cards["steps"]), 0)

    async def test_onboarding_action_help_migration_clears_defaults(self):
        """The #24 repurpose migration clears the legacy empty-state defaults from
        WindowAction.help_* so the help popover only shows authored help (idempotent)."""
        from fullfinity.modules.core.migrations import clear_stale_action_help_defaults

        WindowAction = get_model("WindowAction")
        model_ref = await get_model("ModelRegistry").filter(model__eq="Contact").first()
        stale = await WindowAction.create(
            name="Help Migration Probe",
            model=model_ref,
            module="core",
            help_icon="FileX2",
            help_title="No Records Found",
            help_message="We could not find any records to display here.",
        )
        authored = await WindowAction.create(
            name="Authored Help Probe",
            model=model_ref,
            module="core",
            help_icon="Receipt",
            help_title="Invoices",
            help_message="Bill your customers here.",
        )

        env = env_ctx.get()
        await clear_stale_action_help_defaults(env)
        await clear_stale_action_help_defaults(env)  # idempotent — second run is a no-op

        # Read back via raw SQL: the migration bypasses the ORM, so the ORM's cached
        # instance wouldn't reflect the UPDATE (a real migration runs in a cold process).
        cleared = await env.conn.fetchrow(
            "SELECT help_title, help_message, help_icon FROM windowaction WHERE id = $1", stale.id
        )
        self.assertIsNone(cleared["help_title"])
        self.assertIsNone(cleared["help_message"])
        self.assertEqual(cleared["help_icon"], "CircleHelp")

        # Authored help is untouched.
        kept = await env.conn.fetchrow(
            "SELECT help_title, help_message, help_icon FROM windowaction WHERE id = $1", authored.id
        )
        self.assertEqual(kept["help_title"], "Invoices")
        self.assertEqual(kept["help_message"], "Bill your customers here.")
        self.assertEqual(kept["help_icon"], "Receipt")

    async def test_onboarding_dismiss_action_help_persist(self):
        """dismiss_action_help records the action identifier on the user (idempotent)."""
        OnboardingStep = get_model("OnboardingStep")
        User = get_model("User")

        await OnboardingStep.dismiss_action_help("users_action")
        await OnboardingStep.dismiss_action_help("users_action")  # idempotent

        fresh = await User.filter(id=self.admin.id).first()
        self.assertEqual(fresh.onboarding_state.get("dismissed_action_help", []), ["users_action"])

    async def test_onboarding_dismiss_nudge_persist(self):
        """dismiss_nudge records the model:method key on the user (idempotent)."""
        OnboardingStep = get_model("OnboardingStep")
        User = get_model("User")

        await OnboardingStep.dismiss_nudge("SaleOrder:action_confirm")
        await OnboardingStep.dismiss_nudge("SaleOrder:action_confirm")  # idempotent

        fresh = await User.filter(id=self.admin.id).first()
        self.assertEqual(
            fresh.onboarding_state.get("dismissed_nudges", []), ["SaleOrder:action_confirm"]
        )

    async def test_onboarding_mark_tour_seen_persist(self):
        """mark_tour_seen records the tour once on the user."""
        OnboardingStep = get_model("OnboardingStep")
        User = get_model("User")

        await OnboardingStep.mark_tour_seen("core_chrome")
        await OnboardingStep.mark_tour_seen("core_chrome")  # idempotent

        fresh = await User.filter(id=self.admin.id).first()
        seen = fresh.onboarding_state.get("seen_tours", [])
        self.assertEqual(seen, ["core_chrome"])
