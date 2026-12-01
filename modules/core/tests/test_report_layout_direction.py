# SPDX-License-Identifier: Apache-2.0
"""Every report layout must lay itself out in the render language's direction.

A report renders in the CUSTOMER's language (see `generate_pdf_bytes`), so an Arabic customer
receives an Arabic document. Every layout used to open with a hardcoded `<html lang="en">` and
no `dir` at all, which produced the worst of both: the strings were translated and the page
was not, so the letterhead, the footer corners and every indent stayed laid out for English.

These render each layout `.jinja` from disk with Jinja directly, like
`test_report_layout_pagination.py` — the contract under test is the layout's own markup and
CSS, and the report pipeline would need a ReportTemplate/ReportAction fixture to assert
something none of them participate in. The end-to-end proof that the *customer's* language is
the one that reaches these globals lives in
`sales/tests/test_sale_order_report.py::test_document_direction_follows_the_customers_language`.

Both directions are asserted on purpose. `dir` is emitted unconditionally, so an LTR-only
assertion would pass against a layout that hardcoded either value.
"""

from pathlib import Path

from jinja2 import BaseLoader, Environment

from fullfinity.engine.template_compiler import _page_counter_global
from fullfinity.engine.testing import TestCase

LAYOUTS = (
    "layout_standard",
    "layout_minimal",
    "layout_boxed",
    "layout_classic_left",
    "layout_modern_centered",
    "layout_standalone",
)

LAYOUT_DIR = Path(__file__).resolve().parents[1] / "templates"


class _Ctx(dict):
    """A layout reads `company.x` / `paper_format.x`; attribute access is enough."""

    __getattr__ = dict.get


def _render(layout: str, direction: str, code: str) -> str:
    company = _Ctx(name="My Company", font_family=None, website="mycompany.example", tax_number="GB1")
    paper = _Ctx(
        paper_size="A4",
        orientation="Portrait",
        margin_top=15,
        margin_bottom=20,
        margin_left=15,
        margin_right=15,
    )
    source = (LAYOUT_DIR / f"{layout}.jinja").read_text(encoding="utf-8")
    env = Environment(loader=BaseLoader())
    env.globals["t"] = lambda text, **kwargs: text
    # The report Jinja env publishes these as globals off the resolved render language
    # (`_register_filters`), so a layout reads them without the caller threading a variable.
    env.globals["document_lang"] = code
    env.globals["document_dir"] = direction
    # The report Jinja env installs this global too; a layout calls it for its
    # page-number footer, and an undefined global would raise on render.
    env.globals["page_counter"] = _page_counter_global(env.globals["t"])
    template = env.from_string(source.replace("{% block content %}{% endblock %}", "<p>body</p>"))
    return template.render(company=company, paper_format=paper, title="test", company_image=None)


class TestReportLayoutDirection(TestCase):
    async def test_every_layout_declares_the_render_language_and_direction(self):
        for layout in LAYOUTS:
            english = _render(layout, "ltr", "en")
            self.assertIn('lang="en"', english, f"{layout} must declare the render language")
            self.assertIn('dir="ltr"', english, f"{layout} must declare the direction")

            arabic = _render(layout, "rtl", "ar")
            self.assertIn('lang="ar"', arabic, f"{layout} hardcodes English")
            self.assertIn('dir="rtl"', arabic, f"{layout} hardcodes the direction")

    async def test_page_counter_is_one_translatable_phrase(self):
        """"1 of 5" is a sentence, not a counter with a word wedged between two halves.

        CSS counters can't be interpolated into a translated string, so the phrase is
        translated whole and then split around its placeholders. That is what lets a language
        name the total first — which assembling `counter(page) t('of') counter(pages)` could
        never express, besides offering translators one bare preposition as a key.
        """
        from fullfinity.engine.jinja_filters import create_translate_function

        english = _page_counter_global(create_translate_function({}))()
        self.assertEqual(english, 'counter(page) " of " counter(pages)')

        # A translation that reverses the order must reverse the counters with it.
        reordered = _page_counter_global(
            create_translate_function({"{current} of {total}": "{total} من {current}"})
        )()
        self.assertEqual(reordered, 'counter(pages) " من " counter(page)')
        self.assertNotIn(
            "\\u", reordered,
            "non-ASCII must stay literal — CSS has no \\u escape, so an escaped Arabic "
            "connector would print as the characters 'u0645'",
        )

        # A catalog entry that lost a placeholder falls back rather than printing a page
        # number with no total, or a literal "{total}", on a customer's invoice.
        mangled = _page_counter_global(
            create_translate_function({"{current} of {total}": "page {current}"})
        )()
        self.assertEqual(mangled, english)

    async def test_footer_running_elements_swap_page_corners(self):
        """`@bottom-left`/`@bottom-right` are PHYSICAL page corners — a running element put
        in a fixed one stays there however the text flows, so the company block and the page
        number would print on the wrong sides of an Arabic document. Centred footers
        (`@bottom-center`) are direction-agnostic and deliberately excluded."""
        cases = {
            # layout: (running element that leads in reading order, its LTR corner)
            "layout_standard": ("pageFooterLeft", "left"),
            "layout_classic_left": ("pageFooter", "left"),
            "layout_minimal": ("pageFooterRight", "right"),
        }
        opposite = {"left": "right", "right": "left"}

        for layout, (element, ltr_corner) in cases.items():
            english = _render(layout, "ltr", "en")
            arabic = _render(layout, "rtl", "ar")
            self.assertIn(
                f"@bottom-{ltr_corner} {{\n          content: element({element});",
                english,
                f"{layout}: English footer moved off its own corner",
            )
            self.assertIn(
                f"@bottom-{opposite[ltr_corner]} {{\n          content: element({element});",
                arabic,
                f"{layout}: footer stayed in the physical {ltr_corner} corner in Arabic",
            )
