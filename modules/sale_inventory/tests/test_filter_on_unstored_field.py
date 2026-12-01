# SPDX-License-Identifier: Apache-2.0
"""Filtering on a calculated, unstored field names the mistake instead of crashing the query.

`deliveries_count` on a sale order is calculated and not stored, so it has no column. The
filter compiler used to emit `saleorder.deliveries_count` anyway, and the database's "column
does not exist" came back from /api/query as an opaque 500.
"""

from fullfinity.engine.Q import Q, QParseError
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestFilterOnUnstoredField(TestCase):
    async def test_an_unstored_calculated_field_is_refused_by_name(self):
        SaleOrder = get_model("SaleOrder")
        field = SaleOrder._fields["deliveries_count"]
        self.assertFalse(field.store)
        with self.assertRaises(QParseError) as caught:
            await SaleOrder.filter(Q(deliveries_count__gt=0)).all()
        self.assertIn("deliveries_count", str(caught.exception))
        self.assertIn("not stored", str(caught.exception))

    async def test_a_stored_field_still_filters(self):
        await get_model("SaleOrder").filter(Q(state="Quote")).all()
