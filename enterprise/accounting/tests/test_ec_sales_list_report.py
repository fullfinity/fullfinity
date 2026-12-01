# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The EC Sales List on screen: one row per customer VAT number, goods and services side by
side, and the customers who have no VAT number called out rather than dropped.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting -k test_ec_sales_list_report
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.enterprise.accounting.models.financial_report import _build_ec_sales_list


class TestEcSalesListReport(TestCase):
    async def test_a_customers_goods_and_services_share_one_row(self):
        report = _build_ec_sales_list({
            "date_from": "2026-01-01", "date_to": "2026-03-31", "company_name": "Co",
            "lines": [
                {"vat_number": "FR123", "customer": "Atelier", "kind": "Goods", "amount": 1000.0},
                {"vat_number": "FR123", "customer": "Atelier", "kind": "Services", "amount": 250.0},
                {"vat_number": "EL094", "customer": "Elliniki", "kind": "Goods", "amount": 400.0},
            ],
            "total_goods": 1400.0, "total_services": 250.0, "missing_vat_numbers": [],
        }, None)
        self.assertEqual(len(report["rows"]), 2)
        self.assertEqual(report["rows"][0]["values"], {"goods": 1000.0, "services": 250.0})
        self.assertEqual(report["totals"]["values"], {"goods": 1400.0, "services": 250.0})

    async def test_a_missing_vat_number_is_called_out(self):
        report = _build_ec_sales_list({
            "date_from": "2026-01-01", "date_to": "2026-03-31", "company_name": "Co",
            "lines": [{"vat_number": "", "customer": "Atelier", "kind": "Goods", "amount": 10.0}],
            "total_goods": 10.0, "total_services": 0.0, "missing_vat_numbers": ["Atelier"],
        }, None)
        self.assertIn("Atelier", report["rows"][-1]["label"])

    async def test_the_report_runs_for_a_company(self):
        company = await get_model("Company").filter().order_by("id ASC").first()
        report = await get_model("FinancialReportData").new({
            "report_type": "EC Sales List",
            "date_from": date(2026, 1, 1),
            "date_to": date(2026, 3, 31),
            "company": company.id,
        })
        data = await report.action_get_data()
        self.assertEqual(data["title"], "EC Sales List")
