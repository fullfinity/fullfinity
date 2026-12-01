# SPDX-License-Identifier: Apache-2.0
"""Fixture test for the promotions `complex` ledger hook (schema_changes.yaml).

A complex entry runs a hand-written transform whose correctness is only checkable by
example, so the schema gate requires a fixture that exercises it on a real database.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.modules.promotions.migrations import buy_x_get_y_quantities_to_float


class BuyXGetYQuantitiesToFloatTest(TestCase):
    """`complex`: Promotion.buy_quantity / get_quantity widen from a count to a quantity."""

    async def _table(self):
        return self.env.model_registry["Promotion"]["_table_name"]

    async def test_retype_keeps_existing_counts_and_accepts_fractions(self):
        """Whole counts survive the widening, and the column then holds a fraction."""
        env = self.env
        conn = env.conn
        table = await self._table()
        Promotion = get_model("Promotion")

        promotion = await Promotion.create(
            code="RETYPE-BXGY",
            discount_type="Buy X Get Y",
            buy_quantity=2,
            get_quantity=1,
            state="Active",
        )

        # Put the column back the way it shipped, so the hook has something to widen.
        await self.execute_ddl(
            f'ALTER TABLE {table} ALTER COLUMN buy_quantity TYPE integer USING round(buy_quantity)::integer, '
            f'ALTER COLUMN get_quantity TYPE integer USING round(get_quantity)::integer'
        )

        await buy_x_get_y_quantities_to_float(env)

        for column in ("buy_quantity", "get_quantity"):
            dtype = await conn.fetchval(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = $1 AND column_name = $2",
                table, column,
            )
            self.assertEqual(dtype, "double precision", f"{column} was not widened: {dtype}")

        row = await conn.fetchrow(
            f'SELECT buy_quantity, get_quantity FROM {table} WHERE id = $1', promotion.id
        )
        self.assertAlmostEqual(row["buy_quantity"], 2.0, places=6)
        self.assertAlmostEqual(row["get_quantity"], 1.0, places=6)

        # The whole point of the change: a half is representable now.
        await conn.execute(
            f'UPDATE {table} SET get_quantity = 0.5 WHERE id = $1', promotion.id
        )
        self.assertAlmostEqual(
            await conn.fetchval(f'SELECT get_quantity FROM {table} WHERE id = $1', promotion.id),
            0.5,
            places=6,
        )


class SplitCouponsIntoPromotionsAndGiftCardsTest(TestCase):
    """`data` id=25: gift cards move out of the promotion table, keeping their ids."""

    async def test_gift_card_rows_move_and_keep_their_ids(self):
        """A gift-card row lands in `giftcard` under the same id, and leaves `promotion`.

        The id is the whole point: the transaction log, the order tender and the POS line
        that sold the card all reference it by number, and none of them are rewritten.
        """
        from fullfinity.modules.promotions.migrations import (
            split_coupons_into_promotions_and_gift_cards,
        )

        env = self.env
        conn = env.conn
        promotion_table = env.model_registry["Promotion"]["_table_name"]
        gift_card_table = env.model_registry["GiftCard"]["_table_name"]

        # Put the shared table back the way it was: a `coupon_type` column, and a
        # gift-card row sitting in it.
        await self.execute_ddl(
            f'ALTER TABLE {promotion_table} ADD COLUMN IF NOT EXISTS coupon_type varchar, '
            f'ADD COLUMN IF NOT EXISTS initial_balance numeric, '
            f'ADD COLUMN IF NOT EXISTS recipient_email varchar'
        )
        Promotion = get_model("Promotion")
        stranded = await Promotion.create(
            code="SPLIT-ME",
            name="A card stuck in the wrong table",
            discount_type="Percentage",
            state="Active",
        )
        card_id = stranded.id
        await conn.execute(
            f"UPDATE {promotion_table} SET coupon_type = 'Gift Card', initial_balance = 75, "
            f"recipient_email = 'holder@example.com' WHERE id = $1",
            card_id,
        )

        await split_coupons_into_promotions_and_gift_cards(env)

        moved = await conn.fetchrow(
            f'SELECT id, code, initial_balance, recipient_email FROM {gift_card_table} WHERE id = $1',
            card_id,
        )
        self.assertIsNotNone(moved, "the gift card did not arrive in its own table")
        self.assertEqual(moved["id"], card_id, "the id changed — every reference to it is now wrong")
        self.assertEqual(moved["code"], "SPLIT-ME")
        self.assertAlmostEqual(float(moved["initial_balance"]), 75.0, places=2)
        self.assertEqual(moved["recipient_email"], "holder@example.com")

        left_behind = await conn.fetchval(
            f'SELECT 1 FROM {promotion_table} WHERE id = $1', card_id
        )
        self.assertIsNone(left_behind, "the row is still in the promotion table as well")

        # The sequence must be past the carried ids, or the next card issued collides
        # with one that was moved. Asserted by issuing one, which is the thing that
        # would actually break.
        GiftCard = get_model("GiftCard")
        fresh = await GiftCard.create(code="AFTER-SPLIT", state="Draft")
        self.assertGreater(fresh.id, card_id, "the id sequence still points inside the carried ids")

        # Running it again changes nothing.
        await split_coupons_into_promotions_and_gift_cards(env)
        self.assertEqual(
            await conn.fetchval(f'SELECT count(*) FROM {gift_card_table} WHERE id = $1', card_id), 1
        )
