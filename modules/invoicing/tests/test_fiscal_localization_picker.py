# SPDX-License-Identifier: Apache-2.0
"""The Fiscal Localization setting offers, and adopts, only packs that bring a chart of
accounts and taxes. The Localization category also holds time off, payroll, statutory-report
and e-invoicing packs; picking one of those used to install it and record it as the company's
fiscal localization, so the books' country-specific behaviour stopped finding the real pack.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k fiscal_localization_picker
"""
from fullfinity.engine.base import ValidationError, get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class FiscalLocalizationPickerTest(TestCase):
    async def test_picker_offers_only_accounting_packs(self):
        Module = get_model("Module")
        field = get_model("Configuration")._fields["fiscal_localization"]
        offered = await Module.filter(eval(field.filter)).all()
        identifiers = {m.identifier for m in offered}
        self.assertIn("l10n_gb", identifiers)
        self.assertIn("l10n_ae", identifiers)
        for not_fiscal in ("l10n_ae_hr", "l10n_ae_payroll", "l10n_gb_reports", "l10n_de_datev"):
            self.assertNotIn(not_fiscal, identifiers)
        for module in offered:
            self.assertIn("invoicing", module.dependencies or [], module.identifier)

    async def test_saving_a_non_accounting_pack_is_refused(self):
        timeoff_pack = await get_model("Module").filter(identifier="l10n_ae_hr").first()
        self.assertIsNotNone(timeoff_pack)
        config = await get_model("Configuration").new({"fiscal_localization": timeoff_pack.id})
        with self.assertRaises(ValidationError):
            await config.action_save()
