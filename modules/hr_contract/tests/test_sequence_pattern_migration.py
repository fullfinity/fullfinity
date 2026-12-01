# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `add_year_to_contract_reference_pattern` data migration.

The contract reference sequence shipped as `CON/` with a Yearly reset. A reset keeps a
separate counter per period, so the first contract of every year formatted identically
against a unique `contract_ref` — the module's own demo data spans 2018-2026 and could not
install, and a real database meets it on 1 January.

The seed is `apply_once` — a numbering scheme belongs to the customer, and a re-appliable
seed would revert their prefix on every module update — so correcting the data file fixes
only NEW databases. Existing ones need this hook.

What matters here is the NARROWNESS: it repairs the row only while it still looks like what
we shipped, so a customer who set their own prefix keeps it.

Run: ./fullfinity-server -c config.yaml test --module hr_contract -k sequence_pattern
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.hr_contract.migrations import add_year_to_contract_reference_pattern

SHIPPED_BROKEN_PREFIX = "CON/"
FIXED_PREFIX = "CON-%(year)s-"


class TestContractSequencePatternMigration(TestCase):
    async def _sequence(self):
        return await get_model("Sequence").filter(identifier="hr_contract_sequence").get()

    async def _as_an_existing_database(self):
        """Wind the seeded row back to what an already-installed database still carries."""
        sequence = await self._sequence()
        await sequence.update(prefix=SHIPPED_BROKEN_PREFIX)

    async def test_repairs_the_pattern_we_shipped(self):
        await self._as_an_existing_database()

        await add_year_to_contract_reference_pattern(self.env)

        sequence = await self._sequence()
        self.assertEqual(
            sequence.prefix, FIXED_PREFIX,
            "the shipped pattern survived — this database still re-issues CON/00001 every January",
        )

    async def test_two_years_no_longer_format_the_same_reference(self):
        """The invariant the pattern exists for, asserted end to end rather than by string
        comparison: a Yearly counter restarts, so the year has to reach the output."""
        await self._as_an_existing_database()
        await add_year_to_contract_reference_pattern(self.env)

        sequence = await self._sequence()
        first_of_2030 = await sequence.generate_sequence(date(2030, 1, 5))
        first_of_2031 = await sequence.generate_sequence(date(2031, 1, 5))

        self.assertNotEqual(
            first_of_2030, first_of_2031,
            "the first contract of two different years got the same reference — contract_ref "
            "is unique, so the second one cannot be created",
        )
        self.assertEqual(first_of_2030, "CON-2030-00001")
        self.assertEqual(first_of_2031, "CON-2031-00001")

    async def test_leaves_a_numbering_scheme_the_customer_has_made_their_own(self):
        """Their own prefix means adopted. Rewriting it to correct our mistake would be us
        discarding their work."""
        sequence = await self._sequence()
        await sequence.update(prefix="EMPLOYMENT-")

        await add_year_to_contract_reference_pattern(self.env)

        sequence = await self._sequence()
        self.assertEqual(
            sequence.prefix, "EMPLOYMENT-",
            "a prefix the customer had set was overwritten — the migration is too broad",
        )

    async def test_replays_without_effect_once_the_pattern_is_right(self):
        """It runs once per database via the id clock, and a fresh install already ships the
        corrected pattern — so it must do nothing rather than double-apply."""
        await add_year_to_contract_reference_pattern(self.env)
        await add_year_to_contract_reference_pattern(self.env)

        sequence = await self._sequence()
        self.assertEqual(sequence.prefix, FIXED_PREFIX)
