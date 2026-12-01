# SPDX-License-Identifier: Apache-2.0
"""An Irish company takes up the pack by its country, and files every two months.

Revenue, "When VAT becomes payable": the taxable period is two months, starting on the first
day of January, March, May, July, September and November; Revenue may authorise four- or
six-monthly returns, on the same calendar grid.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_ie -k test_adoption
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.invoicing.models._fiscal import recent_return_periods, return_period_bounds


class IrelandAdoptionTest(TestCase):
    async def test_a_company_in_ireland_adopts_the_pack(self):
        ireland = await get_model("Country").filter(code="IRL").first()
        eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        company = (await get_model("Company").create(
            name="Shannon Foods Ltd", currency=eur.id, country=ireland.id,
        ))[0]
        CompanyConfig = get_model("CompanyConfig")
        pack = await get_model("Module").filter(identifier="l10n_ie").first()
        self.assertEqual(await CompanyConfig.get_value("fiscal_localization", company.id), pack.id)
        self.assertEqual(await CompanyConfig.get_value("tax_return_period", company.id), "Every Two Months")
        sale_tax = await get_model("Tax").filter(identifier="ie_vat_23").first()
        self.assertEqual(int(await CompanyConfig.get_value("default_sale_tax", company.id)), sale_tax.id)

    async def test_two_four_and_six_monthly_periods_follow_the_calendar(self):
        on = date(2026, 11, 25)
        self.assertEqual(return_period_bounds(on, "Every Two Months", "January", "December", 31),
                         (date(2026, 11, 1), date(2026, 12, 31)))
        self.assertEqual(return_period_bounds(date(2026, 2, 28), "Every Two Months", "January", "December", 31),
                         (date(2026, 1, 1), date(2026, 2, 28)))
        self.assertEqual(return_period_bounds(on, "Every Four Months", "January", "December", 31),
                         (date(2026, 9, 1), date(2026, 12, 31)))
        self.assertEqual(return_period_bounds(on, "Every Six Months", "January", "December", 31),
                         (date(2026, 7, 1), date(2026, 12, 31)))
        self.assertEqual(recent_return_periods(date(2026, 3, 10), 3, "Every Two Months", "January", "December", 31),
                         [(date(2026, 3, 1), date(2026, 4, 30)), (date(2026, 1, 1), date(2026, 2, 28)),
                          (date(2025, 11, 1), date(2025, 12, 31))])
