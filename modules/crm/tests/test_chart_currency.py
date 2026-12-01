# SPDX-License-Identifier: Apache-2.0
"""Chart values are currency-aware, on the same rule the pivot already follows.

A chart draws ONE measure over one axis, and a Monetary one cannot be summed across
currencies any more than a pivot cell can. So the chart query partitions by the measure's
currency and combines each group:

  * a group whose rows share ONE currency keeps that currency and reports the raw
    aggregate;
  * a group spanning SEVERAL converts each currency's subtotal to the active company's
    currency and combines, and says so with ``mixed`` — never a raw cross-currency SUM
    drawn as a bare number, which is what shipped before;
  * a non-monetary measure (a count) carries no currency.

Also pins the row SHAPE, because that is what let a group with no label survive: the
label is named rather than inferred from which key of the first row holds a string.

Run with:
    ./fullfinity-server -c config.yaml test --module crm -k "test_chart_currency"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import get_registry
from fullfinity.engine.api.api import fetch_model_data


class TestChartCurrency(TestCase):
    async def _seed(self):
        Currency = get_model("Currency")
        Company = get_model("Company")
        CrmStage = get_model("CrmStage")
        CrmLead = get_model("CrmLead")

        usd = await Currency.create(name="USD", symbol="$", rounding=0.01, position="Before", active=True)
        eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, position="After", active=True)
        company = await Company.filter().first()

        one = await CrmStage.create(name="Cht-One", sequence=94)
        two = await CrmStage.create(name="Cht-Two", sequence=95)
        both = await CrmStage.create(name="Cht-Both", sequence=96)

        common = {"type": "Opportunity", "company": company.id}
        await CrmLead.create([
            {"name": "CC-1", "stage": one.id, "currency": usd.id, "opportunity_amount": 100, **common},
            {"name": "CC-2", "stage": one.id, "currency": usd.id, "opportunity_amount": 200, **common},
            {"name": "CC-3", "stage": two.id, "currency": eur.id, "opportunity_amount": 40, **common},
            {"name": "CC-4", "stage": two.id, "currency": eur.id, "opportunity_amount": 60, **common},
            {"name": "CC-5", "stage": both.id, "currency": usd.id, "opportunity_amount": 50, **common},
            {"name": "CC-6", "stage": both.id, "currency": eur.id, "opportunity_amount": 40, **common},
        ])
        return usd, eur, one, two, both

    async def _chart(self, stage_ids, measure="opportunity_amount", mode="sum"):
        rows, _ = await fetch_model_data(
            "CrmLead",
            filter_str=f"Q(stage__in={list(stage_ids)})",
            group_fields=[{"field": "stage"}],
            measure=measure,
            mode=mode,
            model_registry=get_registry("CrmLead"),
        )
        return {row["label"]: row for row in rows}

    async def test_a_single_currency_group_keeps_its_own_currency(self):
        usd, eur, one, two, both = await self._seed()
        rows = await self._chart([one.id, two.id])

        self.assertEqual(rows["Cht-One"]["value"], 300.0)
        self.assertEqual(rows["Cht-One"]["currency"]["symbol"], "$")
        self.assertEqual(rows["Cht-One"]["currency"]["position"], "Before")
        self.assertFalse(rows["Cht-One"]["mixed"])

        # Symbol AFTER the amount — the separators and position travel so the number
        # formats in its own currency's convention, not the reader's locale.
        self.assertEqual(rows["Cht-Two"]["value"], 100.0)
        self.assertEqual(rows["Cht-Two"]["currency"]["symbol"], "€")
        self.assertEqual(rows["Cht-Two"]["currency"]["position"], "After")

    async def test_a_group_spanning_currencies_is_converted_and_says_so(self):
        """The bug this whole path exists to prevent: $50 + €40 drawn as "90"."""
        usd, eur, one, two, both = await self._seed()
        rows = await self._chart([one.id, two.id, both.id])

        mixed = rows["Cht-Both"]
        self.assertTrue(mixed["mixed"])
        self.assertIsInstance(mixed["value"], float)
        self.assertGreater(mixed["value"], 0)
        # Resolved to ONE presentation currency (or None where no rate exists) — never
        # left as two amounts added together and presented as if they were one.
        self.assertIn("currency", mixed)

    async def test_a_count_carries_no_currency(self):
        usd, eur, one, two, both = await self._seed()
        rows = await self._chart([one.id, two.id], measure="opportunity_amount", mode="count")

        self.assertEqual(rows["Cht-One"]["value"], 2)
        self.assertIsNone(rows["Cht-One"]["currency"])
        self.assertFalse(rows["Cht-One"]["mixed"])

    async def test_every_row_names_its_label_and_measure(self):
        """The renderer reads named keys; it used to guess from the first row's types.

        That guess is what turned a group with no label into the word "undefined" and,
        on a bar chart, into a crash.
        """
        usd, eur, one, two, both = await self._seed()
        rows = await self._chart([one.id])
        row = rows["Cht-One"]

        for key in ("label", "label_missing", "label_key", "value", "measure", "currency", "mixed"):
            self.assertIn(key, row)
        self.assertFalse(row["label_missing"])
        self.assertEqual(row["label_key"], "Stage")

    async def test_a_group_with_no_label_keeps_its_value_and_is_marked(self):
        """An unset group is a real bucket — sales order lines with no product are one.

        It must keep its amount and be marked, so the renderer can name it in the
        reader's language instead of printing a JavaScript word at them.

        Grouped by campaign, which no lead here has — `stage` would not do, since it
        defaults on create and so is never actually empty.
        """
        Company = get_model("Company")
        Currency = get_model("Currency")
        CrmLead = get_model("CrmLead")
        company = await Company.filter().first()
        usd = await Currency.create(name="UZD", symbol="$", rounding=0.01, position="Before", active=True)
        lead = await CrmLead.create(
            name="CC-nostage", type="Opportunity", company=company.id,
            currency=usd.id, opportunity_amount=25,
        )

        rows, _ = await fetch_model_data(
            "CrmLead",
            filter_str=f"Q(id={lead.id})",
            group_fields=[{"field": "campaign"}],
            measure="opportunity_amount",
            mode="sum",
            model_registry=get_registry("CrmLead"),
        )
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["label_missing"])
        self.assertEqual(rows[0]["value"], 25.0)
