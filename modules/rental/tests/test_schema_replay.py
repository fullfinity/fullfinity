# SPDX-License-Identifier: Apache-2.0
"""Fixture test for the rental `data` ledger hook (schema_changes.yaml).

A `data` entry runs a hand-written hook whose correctness is only checkable by example, so
the schema gate requires a fixture that exercises it on a real database.

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_schema_replay
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import Model, env_ctx, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.rental.migrations import (
    promote_terms_conditions_to_html,
    seed_product_rental_quantity,
)
from fullfinity.engine.utils import utc_now


class PromoteRentalTermsToHtmlTest(TestCase):
    """`data` id=1: rewrite plain-text rental terms as the HTML every reader assumes."""

    async def setUp(self):
        RentalOrder = get_model("RentalOrder")
        Contact = get_model("Contact")
        Currency = get_model("Currency")

        currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        contact = (await Contact.create(name="Replay Terms Customer"))[0]
        start = utc_now().replace(microsecond=0) + timedelta(days=7)
        self.order = (await RentalOrder.create(
            contact=contact.id,
            currency=currency.id,
            rental_start=start,
            rental_end=start + timedelta(days=3),
        ))[0]
        self.RentalOrder = RentalOrder

    async def _write(self, value):
        """Set the field and settle it, so the hook's `UPDATE` sees it.

        `Model.update` buffers a single-record write; ORM reads auto-flush but raw SQL does
        not, and the hook is raw SQL by design (one set-based statement over the whole
        table). A real upgrade never races a buffered write — it runs against committed
        data — so the flush belongs here in the fixture, not in the hook.
        """
        await self.order.update(terms_conditions=value)
        await Model.flush()

    async def _stored(self):
        """Read the column straight from the table.

        The hook is one set-based `UPDATE`, so the ORM's record cache still holds the
        pre-migration value — harmless during a real upgrade (caches are rebuilt after it),
        but it means the assertion has to look at the row, not at a cached record.
        """
        env = env_ctx.get()
        table = env.model_registry["RentalOrder"]["_table_name"]
        return await env.conn.fetchval(
            f'SELECT terms_conditions FROM "{table}" WHERE id = $1', self.order.id
        )

    async def test_plain_text_keeps_its_clause_breaks(self):
        await self._write(
            "Equipment must be returned clean.\nFuel is charged at cost.\n\n"
            "Late returns accrue the daily rate."
        )

        await promote_terms_conditions_to_html(env_ctx.get())

        assert (await self._stored()) == (
            "<p>Equipment must be returned clean.<br>Fuel is charged at cost.</p>"
            "<p>Late returns accrue the daily rate.</p>"
        ), (
            "the blank line between clauses has to survive as a paragraph — every reader "
            "renders this field as HTML, so a bare newline reaches the customer as a space"
        )

    async def test_markup_the_customer_already_wrote_is_untouched(self):
        already = "<p>Signed on collection.</p><ul><li>Deposit held</li></ul>"
        await self._write(already)

        await promote_terms_conditions_to_html(env_ctx.get())

        assert (await self._stored()) == already

    async def test_replay_is_idempotent(self):
        await self._write("Net 14.")

        env = env_ctx.get()
        await promote_terms_conditions_to_html(env)
        once = (await self._stored())
        await promote_terms_conditions_to_html(env)

        assert (await self._stored()) == once == "<p>Net 14.</p>", (
            "`-u all` may replay a hook; a second run must not re-wrap what the first wrote"
        )

    async def test_angle_brackets_in_prose_are_escaped_not_mistaken_for_markup(self):
        await self._write("Return to <site address> by 5pm. T&C apply.")

        await promote_terms_conditions_to_html(env_ctx.get())

        assert (await self._stored()) == (
            "<p>Return to &lt;site address&gt; by 5pm. T&amp;C apply.</p>"
        ), "prose that merely looks like a tag is still plain text and must be escaped"

    async def test_an_empty_value_is_left_alone(self):
        await self._write("")
        await promote_terms_conditions_to_html(env_ctx.get())
        assert (await self._stored()) == ""


class SeedProductRentalQuantityTest(TestCase):
    """`data` id=2: a single-variant product shows its variant's Units for Rent."""

    async def _product(self, units):
        product = (await get_model("Product").create(name="Replay Scaffold", is_rentable=True))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await variant.update(rental_quantity=units)
        await Model.flush()
        env = env_ctx.get()
        # The state a database upgraded from before the column existed is in: the product
        # holds the column default while its variant holds the real count.
        table = env.model_registry["Product"]["_table_name"]
        await env.conn.execute(f'UPDATE "{table}" SET rental_quantity = 0 WHERE id = $1', product.id)
        return product

    async def _stored(self, product):
        env = env_ctx.get()
        table = env.model_registry["Product"]["_table_name"]
        return await env.conn.fetchval(f'SELECT rental_quantity FROM "{table}" WHERE id = $1', product.id)

    async def test_the_variant_count_is_copied_onto_the_product(self):
        product = await self._product(8.0)
        await seed_product_rental_quantity(env_ctx.get())
        self.assertEqual(await self._stored(product), 8.0)

    async def test_replay_is_idempotent(self):
        product = await self._product(5.0)
        env = env_ctx.get()
        await seed_product_rental_quantity(env)
        await seed_product_rental_quantity(env)
        self.assertEqual(await self._stored(product), 5.0)


class RecordHandoverMovementsTest(TestCase):
    """`data` id=5: a rental out before the handover ledger gets the movements its
    quantities are now read from."""

    async def setUp(self):
        from fullfinity.modules.rental.migrations import record_handover_movements

        self.hook = record_handover_movements
        self.RentalOrder = get_model("RentalOrder")
        self.Line = get_model("RentalOrderLine")
        self.Movement = get_model("RentalMovement")
        currency = await get_model("Currency").filter(name="USD").first() or await get_model("Currency").filter().first()
        contact = (await get_model("Contact").create(name="Replay Handover Customer"))[0]
        product = (await get_model("Product").create(name="Replay Hoist", is_rentable=True, sale_price=10.0))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await variant.update(rental_quantity=10.0)
        self.start = utc_now().replace(microsecond=0) - timedelta(days=10)
        self.order = (await self.RentalOrder.create(
            contact=contact.id, currency=currency.id, rental_start=self.start,
            rental_end=self.start + timedelta(days=5),
        ))[0]
        self.line = (await self.Line.create(
            order=self.order.id, display_type="Product", product_variant=variant.id, quantity=4.0,
        ))[0]

    async def _as_before_the_ledger(self, state, returned=0.0, lost=0.0, returned_at=None):
        """The rows a database upgraded from before the ledger holds: the order's state and
        stamps, and the line's quantities as plain numbers, with no movements."""
        await Model.flush()
        env = env_ctx.get()
        order_t = env.model_registry["RentalOrder"]["_table_name"]
        line_t = env.model_registry["RentalOrderLine"]["_table_name"]
        await env.conn.execute(
            f'UPDATE "{order_t}" SET state = $1, picked_up_at = $2, returned_at = $3 WHERE id = $4',
            state, self.start, returned_at, self.order.id)
        await env.conn.execute(
            f'UPDATE "{line_t}" SET qty_returned = $1, qty_lost = $2 WHERE id = $3',
            returned, lost, self.line.id)

    async def _moves(self):
        return [(m.kind, m.quantity) for m in await self.Movement.filter(rental_line=self.line.id).all()]

    async def test_a_returned_line_gets_its_pickup_return_and_loss(self):
        back = self.start + timedelta(days=6)
        await self._as_before_the_ledger("Returned", returned=4.0, lost=1.0, returned_at=back)
        await self.hook(env_ctx.get())
        self.assertEqual(await self._moves(), [("Pickup", 4.0), ("Return", 3.0), ("Loss", 1.0)])
        line = await self.Line.filter(id=self.line.id).first()
        self.assertEqual((line.qty_picked_up, line.qty_returned, line.qty_lost, line.qty_out),
                         (4.0, 4.0, 1.0, 0.0))

    async def test_a_line_still_out_reads_as_out(self):
        await self._as_before_the_ledger("Picked Up")
        await self.hook(env_ctx.get())
        self.assertEqual(await self._moves(), [("Pickup", 4.0)])
        self.assertEqual((await self.Line.filter(id=self.line.id).first()).qty_out, 4.0)

    async def test_replay_adds_nothing(self):
        await self._as_before_the_ledger("Picked Up")
        env = env_ctx.get()
        await self.hook(env)
        await self.hook(env)
        self.assertEqual(await self._moves(), [("Pickup", 4.0)])

    async def test_a_quote_gets_no_movements(self):
        await self.hook(env_ctx.get())
        self.assertEqual(await self._moves(), [])
