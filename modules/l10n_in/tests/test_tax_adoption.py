# SPDX-License-Identifier: Apache-2.0
"""Fiscal-localization tax adoption for India.

Selecting a fiscal localization adopts that pack's taxes for the company (scoping the
shared, company-less tax records to it via FkTaxCompany) and writes that company's
default sale/purchase tax — per company, so a second company adopting a different
localization can't clobber the first's defaults.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, as_company


class TestInTaxAdoption(TestCase):
    async def test_adoption_scopes_taxes_and_sets_defaults(self):
        Module = get_model("Module")
        Company = get_model("Company")
        Tax = get_model("Tax")
        FkTaxCompany = get_model("FkTaxCompany")
        CompanyConfig = get_model("CompanyConfig")
        Configuration = get_model("Configuration")

        module = await Module.filter(identifier="l10n_in").first()
        self.assertIsNotNone(module, "l10n_in must be installed")

        gst18 = await Tax.filter(identifier="india_gst_18").first()
        in_gst18 = await Tax.filter(identifier="india_input_gst_18").first()
        self.assertIsNotNone(gst18)
        self.assertIsNotNone(in_gst18)

        company = await Company.create(name=f"IN Adopt {uuid.uuid4().hex[:8]}")

        await Configuration.adopt_localization(module, company.id)

        # The shared india_gst_18 record is now adopted by this company (one row).
        # FkTaxCompany declares `company`, so it is company-isolated — read it under the
        # company we set up, exactly as the adoption code does.
        with as_company(company.id):
            rows = await FkTaxCompany.filter(
                tax__id=gst18.id, company__id=company.id
            ).all()
        self.assertEqual(len(rows), 1)

        # Defaults are written to THIS company (not globally).
        default_sale = await CompanyConfig.get_value("default_sale_tax", company.id)
        default_purchase = await CompanyConfig.get_value("default_purchase_tax", company.id)
        self.assertEqual(int(default_sale), gst18.id)
        self.assertEqual(int(default_purchase), in_gst18.id)

        # Idempotent — a second adoption does not duplicate the junction row.
        await Configuration.adopt_localization(module, company.id)
        with as_company(company.id):
            rows2 = await FkTaxCompany.filter(
                tax__id=gst18.id, company__id=company.id
            ).all()
        self.assertEqual(len(rows2), 1)
