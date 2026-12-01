# SPDX-License-Identifier: Apache-2.0
"""A settings save persists what the user CHANGED — nothing else.

The settings form posts every field it rendered (measured: 74 fields, ~40 of them
company_scoped, across every installed app's tab), so "submitted" is not "chosen".
Writing everything submitted materializes each unset field's Python `default=` into
CompanyConfig, which collapses "never configured" into "deliberately set to the default"
and takes override semantics with it — a blank setting is supposed to mean "resolve this
at the consumption site", and once written it no longer does.

`action_save` therefore compares each submitted company_scoped field against a pristine
transient (the same form with nothing submitted) and writes only the differences — a value
the user merely looked at equals the pristine one and is never stored.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class PartialConfigSaveScopeTest(TestCase):
    async def _company_id(self):
        return get_model("Configuration")._config_company_id()

    async def test_partial_save_preserves_unsubmitted_m2o_setting(self):
        """An unsubmitted company_scoped M2O must survive a save of an unrelated field."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        ReportTemplate = get_model("ReportTemplate")
        company_id = await self._company_id()

        template = await ReportTemplate.filter().first()
        self.assertIsNotNone(template, "need a ReportTemplate to point the setting at")
        await CompanyConfig.set_value("report_layout", template.id, company_id)

        # Save an unrelated setting, exactly as one settings tab would.
        config = await Config.new({"brand_color": "#ff0000"})
        await config.action_save()

        survived = await CompanyConfig.get_value("report_layout", company_id)
        self.assertEqual(
            survived,
            template.id,
            "saving brand_color deleted the unsubmitted report_layout setting",
        )

    async def test_partial_save_preserves_unsubmitted_boolean_setting(self):
        """An unsubmitted company_scoped Boolean must not be reset to its Python default."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        company_id = await self._company_id()

        await CompanyConfig.set_value("require_2fa", True, company_id)

        config = await Config.new({"brand_color": "#00ff00"})
        await config.action_save()

        survived = await CompanyConfig.get_value("require_2fa", company_id)
        self.assertTrue(
            survived,
            "saving brand_color silently turned off require_2fa (security downgrade)",
        )

    async def test_submitting_an_untouched_displayed_value_writes_nothing(self):
        """The real UI case: the form posts EVERY rendered field, touched or not.

        `report_font` is unset, so the form displays its Python default and posts it back
        verbatim. Submitted-but-unchanged must not become stored — otherwise one Save
        converts every displayed default across every tab into a deliberate choice. This is
        the case the submitted-vs-not filter alone cannot catch, because the field genuinely
        WAS submitted.
        """
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        company_id = await self._company_id()

        await CompanyConfig.delete_value("report_font", company_id)

        # Exactly what the browser sends: the displayed value, alongside a real edit.
        config = await Config.new({"brand_color": "#123456", "report_font": "System Default"})
        await config.action_save()

        self.assertIsNone(
            await CompanyConfig.get_value("report_font", company_id),
            "an untouched displayed default was persisted as though the user chose it",
        )
        self.assertEqual(
            await CompanyConfig.get_value("brand_color", company_id),
            "#123456",
            "the field the user actually changed must still be saved",
        )

    async def test_global_params_settings_get_the_same_treatment(self):
        """Global settings live in Params, not CompanyConfig — same rule applies.

        The Params loop in `action_save` walks the same union of every module's fields, so
        without the comparison it rewrites every global setting on every save too.
        """
        Config = get_model("Configuration")
        Params = get_model("Params")

        await Params.filter(name="session_timeout").delete()

        config = await Config.new({"system_name": "Acme Ltd"})
        await config.action_save()

        self.assertIsNone(
            await Params.filter(name="session_timeout").first(),
            "an untouched global setting was written to Params",
        )
        saved = await Params.filter(name="system_name").first()
        self.assertIsNotNone(saved, "the global setting the user changed must be saved")
        self.assertIn("Acme Ltd", saved.value)

    async def test_changed_value_is_written(self):
        """The diff must not swallow real edits."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        company_id = await self._company_id()

        await CompanyConfig.delete_value("report_font", company_id)

        config = await Config.new({"report_font": "Inter"})
        await config.action_save()

        self.assertEqual(await CompanyConfig.get_value("report_font", company_id), "Inter")

    async def test_changed_relation_is_written(self):
        """A relation edit must survive the id-vs-record normalization in the comparison."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        ReportTemplate = get_model("ReportTemplate")
        company_id = await self._company_id()

        template = await ReportTemplate.filter().first()
        self.assertIsNotNone(template)
        await CompanyConfig.delete_value("report_layout", company_id)

        config = await Config.new({"report_layout": template.id})
        await config.action_save()

        self.assertEqual(
            await CompanyConfig.get_value("report_layout", company_id),
            template.id,
            "a chosen relation was compared as unchanged and dropped",
        )

    async def test_resaving_a_stored_value_is_a_no_op(self):
        """Re-submitting an already-stored value must not be treated as a change."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        company_id = await self._company_id()

        await CompanyConfig.set_value("report_font", "Roboto", company_id)

        config = await Config.new({"report_font": "Roboto"})
        await config.action_save()

        self.assertEqual(await CompanyConfig.get_value("report_font", company_id), "Roboto")

    async def test_first_save_does_not_materialize_untouched_python_defaults(self):
        """Saving one tab must NOT write every other unset field's Python default to storage.

        `_default_get` only loads a field that HAS a stored value, so an unset field sits at
        its Python default. Persisting that (the original bug) made "never configured"
        indistinguishable from "explicitly set to the default" after a single save of one
        unrelated setting — which is what makes a config field stop behaving as an override.
        The pristine-diff in `action_save` is what keeps the two apart.
        """
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        company_id = await self._company_id()

        await CompanyConfig.delete_value("report_font", company_id)
        self.assertIsNone(
            await CompanyConfig.get_value("report_font", company_id),
            "precondition: report_font must start unset",
        )

        # Save one unrelated setting on some other tab.
        config = await Config.new({"brand_color": "#123456"})
        await config.action_save()

        self.assertIsNone(
            await CompanyConfig.get_value("report_font", company_id),
            "saving brand_color materialized report_font's Python default into storage",
        )

    async def test_explicit_clear_still_deletes(self):
        """The guard must not break intent: a SUBMITTED blank still clears the setting."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        ReportTemplate = get_model("ReportTemplate")
        company_id = await self._company_id()

        template = await ReportTemplate.filter().first()
        self.assertIsNotNone(template)
        await CompanyConfig.set_value("report_layout", template.id, company_id)

        config = await Config.new({"report_layout": None})
        await config.action_save()

        after = await CompanyConfig.get_value("report_layout", company_id)
        self.assertIsNone(
            after,
            f"an explicitly cleared setting must still read back as cleared (got {after!r})",
        )

    async def test_delete_value_invalidates_the_read_cache(self):
        """`get_value` caches hits, so `delete_value` must evict — or a cleared setting
        keeps reading back its old value even though the row is gone."""
        CompanyConfig = get_model("CompanyConfig")
        company_id = await self._company_id()

        await CompanyConfig.set_value("report_font", "Inter", company_id)
        self.assertEqual(await CompanyConfig.get_value("report_font", company_id), "Inter")

        await CompanyConfig.delete_value("report_font", company_id)

        self.assertIsNone(
            await CompanyConfig.get_value("report_font", company_id),
            "delete_value left a stale cached value behind",
        )
