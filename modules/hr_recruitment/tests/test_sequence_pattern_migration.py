# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `add_year_to_applicant_reference_pattern` data migration.

The applicant reference sequence shipped as `APP/` with a Yearly reset. A reset keeps a
separate counter per period, so the first applicant of every year formatted identically as
APP/00001 against a unique `applicant_ref`. Applicants take their number from the current
date rather than a field on the record, which makes this a New Year's Day failure: the first
applicant of January cannot be created.

The seed is `apply_once` — a numbering scheme belongs to the customer, and a re-appliable
seed would revert their prefix on every module update — so correcting the data file fixes
only NEW databases. Existing ones need this hook.

Run: ./fullfinity-server -c config.yaml test --module hr_recruitment -k sequence_pattern
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.hr_recruitment.migrations import add_year_to_applicant_reference_pattern

SHIPPED_BROKEN_PREFIX = "APP/"
FIXED_PREFIX = "APP-%(year)s-"


class TestApplicantSequencePatternMigration(TestCase):
    async def _sequence(self):
        return await get_model("Sequence").filter(identifier="hr_applicant_sequence").get()

    async def _as_an_existing_database(self):
        """Wind the seeded row back to what an already-installed database still carries."""
        sequence = await self._sequence()
        await sequence.update(prefix=SHIPPED_BROKEN_PREFIX)

    async def test_repairs_the_pattern_we_shipped(self):
        await self._as_an_existing_database()

        await add_year_to_applicant_reference_pattern(self.env)

        sequence = await self._sequence()
        self.assertEqual(
            sequence.prefix, FIXED_PREFIX,
            "the shipped pattern survived — this database still re-issues APP/00001 every January",
        )

    async def test_two_years_no_longer_format_the_same_reference(self):
        """The invariant the pattern exists for: a Yearly counter restarts, so the year has
        to reach the output."""
        await self._as_an_existing_database()
        await add_year_to_applicant_reference_pattern(self.env)

        sequence = await self._sequence()
        first_of_2030 = await sequence.generate_sequence(date(2030, 1, 5))
        first_of_2031 = await sequence.generate_sequence(date(2031, 1, 5))

        self.assertNotEqual(
            first_of_2030, first_of_2031,
            "the first applicant of two different years got the same reference — "
            "applicant_ref is unique, so the second one cannot be created",
        )
        self.assertEqual(first_of_2030, "APP-2030-00001")
        self.assertEqual(first_of_2031, "APP-2031-00001")

    async def test_leaves_a_numbering_scheme_the_customer_has_made_their_own(self):
        sequence = await self._sequence()
        await sequence.update(prefix="CANDIDATE-")

        await add_year_to_applicant_reference_pattern(self.env)

        sequence = await self._sequence()
        self.assertEqual(
            sequence.prefix, "CANDIDATE-",
            "a prefix the customer had set was overwritten — the migration is too broad",
        )

    async def test_replays_without_effect_once_the_pattern_is_right(self):
        await add_year_to_applicant_reference_pattern(self.env)
        await add_year_to_applicant_reference_pattern(self.env)

        sequence = await self._sequence()
        self.assertEqual(sequence.prefix, FIXED_PREFIX)
