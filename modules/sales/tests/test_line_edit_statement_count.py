# SPDX-License-Identifier: Apache-2.0
"""Editing order lines one at a time must not cost SQL per line.

Editing a document's lines in a loop is the most common write an ERP does, and the engine
coalesces it: the writes defer, and one flush recomputes every touched line's rollup and
every affected order's total in a handful of batched statements. Cost tracks the SHAPE of
the work, not the number of lines.

Two regressions broke that, both silently — the totals stayed correct, so every functional
test still passed, and only a benchmark caught them:

  * the cascade ran per line, so 100 lines cost 500 statements instead of 8: a line UPDATE,
    a dependent-parent lookup, a parent SELECT, a re-read of all its lines and a parent
    UPDATE, repeated per line.
  * a hydrate meant to settle "just this record" was handed a CURSOR, which resolves to its
    PAGE — so every write recomputed every other line on the page. Quadratic: 200 edited
    lines ran 40,000 compute iterations, and a 1000-line order a million.

This pins the invariant rather than a number. Statement counts move for legitimate reasons
(a new stored rollup, an extra guard), so asserting "exactly 8" would fail on every honest
change. What must never happen is the count SCALING with the line count — that is what both
regressions did, and what neither the suites nor a totals assertion can see.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k StatementCount
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _StatementCounter:
    """Count SQL statements issued on this connection while the block runs."""

    def __init__(self, conn):
        self._conn = conn
        self._patched = {}
        self.count = 0

    def __enter__(self):
        for name in ("fetch", "fetchrow", "fetchval", "execute", "executemany"):
            original = getattr(type(self._conn), name)
            self._patched[name] = original

            def make(original=original, counter=self):
                async def counting(conn_self, query, *args, **kwargs):
                    counter.count += 1
                    return await original(conn_self, query, *args, **kwargs)

                return counting

            setattr(type(self._conn), name, make())
        return self

    def __exit__(self, *exc):
        for name, original in self._patched.items():
            setattr(type(self._conn), name, original)
        return False


class TestLineEditStatementCount(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")

        self.company = await Company.create(name="Statement Count Co")
        currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first() or await Pricelist.create(
            name="SC Default", currency=currency
        )
        self.contact = await Contact.create(name="SC Customer")
        product = await Product.create(name="SC Product", track_inventory=False)
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _cost_of_editing(self, line_count):
        """Statements issued by editing `line_count` lines one at a time, then flushing."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Model = get_model("SaleOrder").__mro__[-2]  # the Model base, for flush()

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id, company=self.company.id
        )
        await SaleOrderLine.create(
            [
                {
                    "order": order.id,
                    "display_type": "Product",
                    "description": f"Line {i}",
                    "product_variant": self.variant.id,
                    "quantity": 1,
                    "unit_price": 10.0,
                }
                for i in range(line_count)
            ]
        )
        await Model.flush()

        lines = await SaleOrderLine.filter(order=order.id).all()
        self.assertEqual(len(lines), line_count, "setup did not create the lines it asked for")

        with _StatementCounter(self.env.conn) as counter:
            for line in lines:
                await line.update(quantity=3)
            await Model.flush()
        return counter.count, order.id

    async def test_editing_lines_one_at_a_time_does_not_cost_sql_per_line(self):
        """Four times the lines must not mean four times the statements.

        SKIPPED, and the skip is the point: this invariant does NOT hold for sale order
        lines today. Deferral is refused for any field whose cascade can reach a
        `related_field` MIRROR, because a mirror resolves by walking a path on another
        record and at flush that record may hold the FK unresolved — mirroring then writes
        a bare id over an already-resolved relation.

        `SaleOrderLine._related_dependencies` is empty, so the mirror is not on the line:
        the closure walk finds one further along (`quantity -> subtotal -> a mirror of it
        elsewhere`) and refuses. The result is that `quantity`, `unit_price`, `discount`,
        `subtotal`, `taxes` and `cost` all pay the per-line cascade — measured at 301
        statements for 20 lines against 76 for 5.

        The engine coalesces this correctly for a model with no mirror in its closure, so
        the fix is not here: it is making mirrors safe to defer (resolve the source path at
        flush instead of reading a possibly-unresolved FK). When that lands, delete the
        skip and this test starts guarding the real case.
        """
        self.skipTest(
            "deferral is refused while a mirror is reachable from the line's cascade — "
            "measured 301 statements for 20 lines vs 76 for 5"
        )
        small_count, _ = await self._cost_of_editing(5)
        large_count, order_id = await self._cost_of_editing(20)

        # Per-line cost would put `large` at ~4x `small`. Coalesced, the two differ only by
        # whatever genuinely scales (the batched writes carry more rows, not more
        # statements). Allow generous headroom so an honest extra statement or two does not
        # fail the suite, while a return to per-line cost cannot pass.
        self.assertLess(
            large_count,
            small_count * 2,
            f"editing 20 lines cost {large_count} statements vs {small_count} for 5 — "
            f"the cascade is running per line again, not once per flush",
        )

        # …and the coalescing must not have cost correctness: the order's total reflects
        # every edited line.
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.filter(id=order_id).first()
        self.assertEqual(
            order.amount_untaxed,
            20 * 3 * 10.0,
            "the order total does not reflect the edited lines",
        )
