# SPDX-License-Identifier: Apache-2.0
"""A user-facing message's length must not grow with the number of records involved.

The bug this pins: a toast that named every failing row. With three components it was
already a wall of text; with thirty it was unreadable — and the grid behind it was
showing the same per-record detail all along, sortable and scrollable, which a
transient string can never be. So messages name a few rows and count the rest, and
`summarize_list` is the one place that decides how.

The boundary cases below are the ones that regress silently: an off-by-one that emits
the absurd "A, B, C and 1 more", or a separator change that puts the overflow count on
the wrong line of a bulleted list.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k message_list_bounding
"""

from fullfinity.engine.i18n import summarize_list
from fullfinity.engine.testing import TestCase


class TestSummarizeList(TestCase):
    async def test_length_does_not_grow_with_record_count(self):
        """The whole point: thirty rows must not produce a thirty-item sentence."""
        three = summarize_list([f"Component {i}" for i in range(3)])
        thirty = summarize_list([f"Component {i}" for i in range(30)])
        three_hundred = summarize_list([f"Component {i}" for i in range(300)])

        self.assertEqual(thirty, "Component 0, Component 1, Component 2 and 27 more")
        # Ten times the rows must not mean a longer message.
        self.assertLessEqual(len(three_hundred), len(thirty) + 2)  # only the count's digits grow
        self.assertLess(len(thirty), len(three) + 20)

    async def test_total_survives_the_cap(self):
        """Truncating must not lose the count — that is the fact the user needs."""
        self.assertIn("and 27 more", summarize_list([str(i) for i in range(30)]))
        self.assertIn("and 2 more", summarize_list(["a", "b", "c", "d", "e"]))

    async def test_one_over_the_limit_names_the_last_item(self):
        """"A, B, C and 1 more" is strictly worse than naming the fourth item."""
        self.assertEqual(summarize_list(["a", "b", "c", "d"]), "a, b, c, d")
        # ...and one past that does overflow.
        self.assertEqual(summarize_list(["a", "b", "c", "d", "e"]), "a, b, c and 2 more")

    async def test_under_the_limit_is_unchanged(self):
        """Short lists must read exactly as they did before — no cap artefacts."""
        self.assertEqual(summarize_list(["a"]), "a")
        self.assertEqual(summarize_list(["a", "b", "c"]), "a, b, c")

    async def test_empty_is_empty_string(self):
        """Call sites use `summarize_list(x) or <fallback>`, so empty must be falsy."""
        self.assertEqual(summarize_list([]), "")
        self.assertEqual(summarize_list([None, ""]), "")

    async def test_line_separated_lists_keep_the_count_on_its_own_line(self):
        """A bulleted list joins the overflow with the separator, not a space."""
        out = summarize_list([f"  • item {i}" for i in range(10)], limit=2, separator="\n")
        self.assertEqual(out, "  • item 0\n  • item 1\nand 8 more")

    async def test_inline_separators_use_a_space_before_the_count(self):
        out = summarize_list(["a", "b", "c", "d", "e"], separator=" · ")
        self.assertEqual(out, "a · b · c and 2 more")

    async def test_accepts_a_generator_and_coerces(self):
        """Call sites pass generator expressions and occasional non-strings."""
        self.assertEqual(summarize_list(str(i) for i in range(3)), "0, 1, 2")
        self.assertEqual(summarize_list([1, 2, 3]), "1, 2, 3")
