# SPDX-License-Identifier: Apache-2.0
"""The report stylesheet's utility classes must beat its component rules.

Report bodies are authored against the Bootstrap contract: a utility (`ps-3`, `border-0`,
`fw-bold`, `text-end`) wins wherever it is applied, because every Bootstrap utility carries
`!important`. `static/css/report.css` is a hand-rolled subset of that vocabulary, and while
it shipped without `!important` the component rules quietly outranked it on specificity —
`.table-sm > tbody > tr > td { padding: .25rem }` (0,2,3) beat `.ps-3` (0,1,0), so every
`class="ps-3"` in the financial statements collapsed to the cell's own padding and the
Profit & Loss, Balance Sheet and Cash Flow statements printed with no hierarchy at all.

Nothing surfaces that: the class is present in the markup, the rule is present in the
stylesheet, and the PDF is simply flat. So these tests assert the *computed* value of a
utility applied to an element a component rule also styles.
"""

from weasyprint import HTML

from fullfinity.engine import reports
from fullfinity.engine.testing import TestCase


def _computed(html: str, tag: str, css_class: str, prop: str, direction: str = "ltr"):
    """Render `html` with the real report stylesheet and read the computed style off the
    first box whose element carries `css_class`.

    `direction` sets the document's `dir`, exactly as a report layout does from the render
    language — the report stylesheet's right-to-left block keys off that attribute.
    """
    document = HTML(string=f'<html dir="{direction}"><body>{html}</body></html>').render(
        stylesheets=[reports.get_report_css()]
    )

    def walk(box):
        yield box
        for child in getattr(box, "children", ()) or ():
            yield from walk(child)

    for box in walk(document.pages[0]._page_box):
        element = getattr(box, "element", None)
        if element is None or box.element_tag != tag:
            continue
        if css_class in (element.get("class") or "").split():
            return box.style[prop]
    raise AssertionError(f"no <{tag} class='{css_class}'> box found in the rendered document")


class TestReportCssUtilities(TestCase):
    """One assertion per collision that actually shipped broken."""

    TABLE = (
        '<table class="table table-sm"><tbody>'
        '<tr><td><strong>Revenue</strong></td></tr>'
        '<tr><td class="ps-3">4000 - Product Sales</td></tr>'
        '<tr><td class="ps-5">4000 - Product Sales</td></tr>'
        '<tr><td class="border-0">no rule under me</td></tr>'
        '<tr><td class="text-end">1,234.00</td></tr>'
        '</tbody></table>'
    )

    async def test_padding_utility_indents_a_table_cell(self):
        """The financial statements' whole hierarchy is `ps-3`/`ps-5` on a `.table-sm` cell."""
        ps3 = _computed(self.TABLE, "td", "ps-3", "padding_left")
        ps5 = _computed(self.TABLE, "td", "ps-5", "padding_left")

        # 1rem and 3rem against a 10pt root; the cell's own padding is 0.25rem.
        self.assertAlmostEqual(ps3.value, 40 / 3, places=3, msg="ps-3 must indent by 1rem")
        self.assertAlmostEqual(ps5.value, 40.0, places=3, msg="ps-5 must indent by 3rem")
        self.assertGreater(ps5.value, ps3.value, "nesting levels must stay distinguishable")

    async def test_border_utility_clears_a_table_cell_rule(self):
        """`.table > tbody > tr > td` sets a bottom border; `border-0` must remove it."""
        width = _computed(self.TABLE, "td", "border-0", "border_bottom_width")
        self.assertEqual(width, 0, "border-0 must beat the table's cell border rule")

    async def test_alignment_utility_survives(self):
        """The other half of every amount column — a canary for the whole utility layer.

        `end`, not `right`: the keyword is resolved against the document's direction at
        layout time, which is what makes an amount column sit on the reading end in both an
        English and an Arabic document. `TestReportRightToLeft` proves it actually moves.
        """
        self.assertEqual(_computed(self.TABLE, "td", "text-end", "text_align_all"), "end")

    async def test_font_weight_utility_beats_the_table_header_rule(self):
        """`.table > thead > tr > th` hard-sets `font-weight: 600`."""
        html = (
            '<table class="table"><thead><tr>'
            '<th class="fw-normal">Account</th></tr></thead>'
            '<tbody><tr><td>x</td></tr></tbody></table>'
        )
        self.assertEqual(_computed(html, "th", "fw-normal", "font_weight"), 400)


class TestReportZebraStriping(TestCase):
    """`table-striped` must tint the line rows and leave the ranked roles alone.

    The tint used to be a literal green hardcoded into three of the five report layouts,
    applied to every `.table` — so it painted over `section`/`total` rows (which state their
    own standing) and printed a green wash on paper for a customer whose brand is anything
    but green. It is now one neutral, token-driven rule in the stylesheet. Both halves fail
    silently if the selector stops matching: the class is in the markup, the rule is in the
    stylesheet, and the grid simply prints flat — or the roles print washed.
    """

    ROWS = (
        '<table class="table table-striped"><tbody>'
        '<tr class="section a"><td>Section</td></tr>'
        '<tr class="b"><td>line</td></tr>'
        '<tr class="total c"><td>Total</td></tr>'
        '<tr class="d"><td>line</td></tr>'
        '<tr class="grand e"><td>Grand</td></tr>'
        '</tbody></table>'
    )

    PLAIN = '<table class="table"><tbody><tr class="p"><td>line</td></tr></tbody></table>'

    async def test_an_odd_line_row_carries_the_stripe(self):
        """Row 1 of a striped grid is tinted — the whole point of the class."""
        html = (
            '<table class="table table-striped"><tbody>'
            '<tr class="odd"><td>line</td></tr>'
            '<tr class="even"><td>line</td></tr>'
            '</tbody></table>'
        )
        odd = _computed(html, "tr", "odd", "background_color")
        even = _computed(html, "tr", "even", "background_color")

        self.assertAlmostEqual(odd.alpha, 0.035, places=4, msg="--row-stripe must resolve")
        self.assertEqual(even.alpha, 0, "only alternate rows carry the tint")

    async def test_the_stripe_is_neutral_not_brand_tinted(self):
        """Brand ink lives on the header rule and section headings, never the line grid."""
        stripe = _computed(self.ROWS, "tr", "b", "background_color")

        self.assertEqual(stripe.space, "srgb", "the tint is authored as plain black-alpha")
        self.assertEqual(
            tuple(stripe.coordinates),
            (0, 0, 0),
            "the zebra tint must be neutral black-alpha, not a hue",
        )

    async def test_ranked_row_roles_are_never_striped(self):
        """`section`/`total`/`grand` sit at odd positions here, where the stripe would
        otherwise paint them and blur the rank they exist to show."""
        for css_class, role in (("a", "section"), ("c", "total"), ("e", "grand")):
            alpha = _computed(self.ROWS, "tr", css_class, "background_color").alpha
            self.assertEqual(alpha, 0, f"a `{role}` row must not be striped")

    async def test_a_plain_table_is_not_striped(self):
        """Striping is opt-in. A layout forcing it on every `.table` is what this replaced."""
        alpha = _computed(self.PLAIN, "tr", "p", "background_color").alpha
        self.assertEqual(alpha, 0, "`.table` alone must print flat")


class TestReportRightToLeft(TestCase):
    """A report renders in the CUSTOMER's language, so an Arabic customer gets an Arabic
    document and the layout emits `dir="rtl"`. The stylesheet has to mirror with it.

    Every assertion here is paired — the RTL value AND the LTR value — because the failure
    mode this guards is not "RTL looks wrong", it is **silence**. The PDF engine implements
    no logical box properties at all: `padding-inline-start` parses, computes to zero and
    does nothing, so a stylesheet written the modern way would print an unindented,
    unmirrored document with no error anywhere. Asserting both sides is what proves the
    override fired rather than the rule simply vanishing.
    """

    TABLE = (
        '<table class="table table-sm"><tbody>'
        '<tr><td class="ps-3">4000 - Product Sales</td></tr>'
        '<tr><td class="level-2">Nested account</td></tr>'
        '<tr><td class="text-end">1,234.00</td></tr>'
        '</tbody></table>'
    )
    BLOCKS = '<div class="notes">Payment terms</div><ul class="list-unstyled"><li>x</li></ul>'

    async def test_padding_utility_indents_from_the_reading_edge(self):
        """`ps-3` is the financial statements' whole hierarchy — it must indent from the
        side the reader starts on, or an Arabic statement prints visually flat."""
        ltr_start = _computed(self.TABLE, "td", "ps-3", "padding_left", "ltr")
        rtl_start = _computed(self.TABLE, "td", "ps-3", "padding_right", "rtl")
        self.assertAlmostEqual(ltr_start.value, 40 / 3, places=3)
        self.assertAlmostEqual(rtl_start.value, 40 / 3, places=3)

        # ...and the side it flipped away from is cleared, or the indent reads as doubled.
        self.assertEqual(_computed(self.TABLE, "td", "ps-3", "padding_left", "rtl").value, 0)

    async def test_statement_depth_indents_from_the_reading_edge(self):
        """`.level-*` is the same hierarchy applied by the statement renderer itself."""
        ltr = _computed(self.TABLE, "td", "level-2", "padding_left", "ltr")
        rtl = _computed(self.TABLE, "td", "level-2", "padding_right", "rtl")
        self.assertGreater(ltr.value, 0, "level-2 must indent in an English statement")
        self.assertAlmostEqual(rtl.value, ltr.value, places=3)
        self.assertEqual(_computed(self.TABLE, "td", "level-2", "padding_left", "rtl").value, 0)

    async def test_accent_stripe_follows_the_reading_edge(self):
        """The notes/terms block is marked by a brand stripe down its starting edge."""
        self.assertEqual(_computed(self.BLOCKS, "div", "notes", "border_left_width", "ltr"), 3)
        self.assertEqual(_computed(self.BLOCKS, "div", "notes", "border_right_width", "ltr"), 0)
        self.assertEqual(_computed(self.BLOCKS, "div", "notes", "border_right_width", "rtl"), 3)
        self.assertEqual(_computed(self.BLOCKS, "div", "notes", "border_left_width", "rtl"), 0)

    async def test_amount_column_lands_on_the_reading_end(self):
        """`text-align: end` is the one logical keyword the engine DOES resolve, so this
        asserts the rendered position rather than the keyword: the amount must physically
        move to the other side of the box when the document is Arabic."""
        positions = {}
        for direction in ("ltr", "rtl"):
            document = HTML(
                string=f'<html dir="{direction}"><body style="margin:0">'
                f'<div style="width:400px"><p class="text-end" style="margin:0">1,234.00</p></div>'
                f"</body></html>"
            ).render(stylesheets=[reports.get_report_css()])

            def walk(box):
                yield box
                for child in getattr(box, "children", ()) or ():
                    yield from walk(child)

            positions[direction] = next(
                box.position_x
                for box in walk(document.pages[0]._page_box)
                if type(box).__name__ == "TextBox"
            )

        self.assertGreater(
            positions["ltr"],
            positions["rtl"],
            "an amount aligned to the reading end must sit further right in English than in Arabic",
        )
