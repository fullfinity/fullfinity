# SPDX-License-Identifier: Apache-2.0
"""
Grouping/aggregating by a `store=False` related field must not emit a column.

`SaleOrderLine.currency` is a related field (`order__currency`, `store=False`) — there is
no `saleorderline.currency_id` column. The pivot path partitions a Monetary measure by its
`currency_field` to avoid summing across currencies, and did so as a bare `currency__id`,
which reaches the database as the non-existent column.
"""

from fullfinity.engine.columnar import ColumnarRecordset
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase
from fullfinity.engine.models import Sum


class TestGroupByRelatedCurrency(TestCase):
    async def test_group_by_related_currency_field(self):
        SaleOrderLine = get_model("SaleOrderLine")

        # The shape the pivot builds: a Monetary measure partitioned by its currency field.
        rows = await (
            SaleOrderLine.filter()
            .annotate(Sum_of_price_total=Sum("price_total"))
            .group_by("currency__id")
            .all()
        )
        self.assertIsInstance(rows, list)

    async def test_group_by_related_company_field(self):
        """Not currency-specific: `company` is the same shape (`order__company`)."""
        SaleOrderLine = get_model("SaleOrderLine")
        rows = await (
            SaleOrderLine.filter()
            .annotate(Sum_of_price_total=Sum("price_total"))
            .group_by("company__id")
            .all()
        )
        self.assertIsInstance(rows, list)

    async def test_filter_kwarg_on_related_currency_field(self):
        """The kwarg form resolves through `build_join_clause`, which had no expansion."""
        SaleOrderLine = get_model("SaleOrderLine")
        rows = await SaleOrderLine.filter(currency__id=None).all()
        # .all() returns the columnar page (list-like); values/group-by stay plain lists.
        self.assertIsInstance(rows, (list, ColumnarRecordset))

    async def test_filter_q_expression_on_related_currency_field(self):
        """The Q form has its own expansion in Q.py and already worked — pinned so the
        two forms can't drift apart again."""
        SaleOrderLine = get_model("SaleOrderLine")
        rows = await SaleOrderLine.filter(Q(currency__id=None)).all()
        self.assertIsInstance(rows, (list, ColumnarRecordset))
