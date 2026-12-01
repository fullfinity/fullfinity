# SPDX-License-Identifier: Apache-2.0
"""`bounded_int` — reading an integer out of untrusted input without an error page.

Route code used to call `int()` straight on a query parameter, so `?page=abc` — a truncated
link, a typo, a crawler — raised `ValueError` and returned a 500 from pages that were
otherwise fine. Several of those routes are public. A value that parsed could still be
unusable: a page below 1 makes a negative OFFSET, which fails in the database rather than in
Python, and an unbounded page size lets one request ask for a whole table.

Pinned here because seven call sites across portal, ecommerce, blog and deploy now share
this one behaviour, and a change to it changes all of them.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import bounded_int


class BoundedIntTest(TestCase):
    async def test_a_real_number_passes_through(self):
        self.assertEqual(bounded_int("3", default=1), 3)
        self.assertEqual(bounded_int(3, default=1), 3)

    async def test_unparseable_becomes_the_default(self):
        for junk in ("abc", "", "   ", "1.5", "9e9", "1,2", None, [], {}, object()):
            self.assertEqual(bounded_int(junk, default=7), 7, f"failed for {junk!r}")

    async def test_below_the_minimum_is_floored(self):
        """A page below 1 produces a negative OFFSET, which the database rejects."""
        self.assertEqual(bounded_int("0", default=1), 1)
        self.assertEqual(bounded_int("-5", default=1), 1)
        self.assertEqual(bounded_int(-5, default=1, minimum=10), 10)

    async def test_above_the_maximum_is_capped(self):
        """An unbounded page size is a request for the entire table."""
        self.assertEqual(bounded_int("99999999", default=10, maximum=100), 100)
        self.assertEqual(bounded_int("50", default=10, maximum=100), 50)

    async def test_no_maximum_means_no_ceiling(self):
        self.assertEqual(bounded_int("99999999", default=1), 99999999)

    async def test_the_default_is_returned_verbatim_even_outside_the_bounds(self):
        """The default is the caller's considered answer, not another candidate to clamp —
        so a caller can use it as a sentinel without it being silently rewritten."""
        self.assertEqual(bounded_int("abc", default=0), 0)
        self.assertEqual(bounded_int("abc", default=500, maximum=100), 500)

    async def test_non_ascii_digits_are_numbers(self):
        """`int()` accepts any Unicode decimal digit, so '٣' is page 3 — a real page for a
        real reader. Pinned so it is not mistaken for junk and rejected later."""
        self.assertEqual(bounded_int("٣", default=1), 3)
