# SPDX-License-Identifier: Apache-2.0
"""Every report layout must repeat its letterhead on every page — at its own height.

A one-page report hides this completely: the letterhead is at the top, the footer is at the
bottom, and both look correct. It only shows up on the second page of a real document — a
sales order with enough lines to wrap — where the footer repeats and the letterhead does not,
so page 2 arrives with no company name, no address, and nothing identifying the sender.

The cause was structural rather than cosmetic. The footers were already running elements
(`position: running(...)` fed into an `@bottom-*` margin box, which paged media repeats), but
each layout's `<header class="report-header">` was an ordinary block in the body, and a block
in the body is laid out once. Nothing about the markup hints at the difference.

The fix is `.page-frame` (report.css): the header sits in a `thead`, which repeats by
definition and at its own natural height. See that block for why the symmetric `@top-*`
margin-box approach was tried and rejected — it repeats correctly and still looks broken,
which is why the third test here exists.

These render the layout `.jinja` from disk with Jinja directly rather than through the report
pipeline: the contract under test is the layout's own CSS and markup, and going through the
pipeline would need a ReportTemplate/ReportAction/paper-format fixture to assert something
none of those participate in.
"""

from pathlib import Path

from jinja2 import BaseLoader, Environment
from weasyprint import HTML

from fullfinity.engine.reports import get_font_config, get_report_css, get_static_path
from fullfinity.engine.template_compiler import _page_counter_global
from fullfinity.engine.testing import TestCase

LAYOUTS = (
    "layout_standard",
    "layout_minimal",
    "layout_boxed",
    "layout_classic_left",
    "layout_modern_centered",
)

LAYOUT_DIR = Path(__file__).resolve().parents[1] / "templates"

PAPER_MARGIN_MM = 15
MM_TO_PX = 96 / 25.4


class _Ctx(dict):
    """A layout reads `company.x` / `paper_format.x`; a dict with attribute access is enough."""

    __getattr__ = dict.get


def _render(layout: str, line_count: int = 45):
    company = _Ctx(
        name="My Company",
        font_family=None,
        street="120 Harbour Road",
        city="Bristol",
        zip="BS1 4TT",
        phone="+1 555 0134",
        email="hello@mycompany.example",
        website="mycompany.example",
        tax_number="GB123456789",
    )
    paper = _Ctx(
        paper_size="A4",
        orientation="Portrait",
        margin_top=PAPER_MARGIN_MM,
        margin_bottom=20,
        margin_left=15,
        margin_right=15,
    )
    rows = "\n".join(
        f"<tr><td>{i}</td><td>[SKU-{i:03d}] Apex Standing Desk</td><td>$450.00</td></tr>"
        for i in range(1, line_count + 1)
    )
    body = (
        '<div class="report-content"><h1 class="h1 mb-1">Sales Order</h1>'
        f'<table class="table"><tbody>{rows}</tbody></table></div>'
    )

    source = (LAYOUT_DIR / f"{layout}.jinja").read_text(encoding="utf-8")
    env = Environment(loader=BaseLoader())
    env.globals["t"] = lambda text, **kwargs: text
    # The report Jinja env installs this global too; a layout calls it for its
    # page-number footer, and an undefined global would raise on render.
    env.globals["page_counter"] = _page_counter_global(env.globals["t"])
    page = env.from_string(
        source.replace("{% block content %}{% endblock %}", "{{ BODY }}")
    ).render(company=company, paper_format=paper, title="test", company_image=None, BODY=body)

    return HTML(string=page, base_url=get_static_path()).render(
        stylesheets=[get_report_css()], font_config=get_font_config()
    )


def _boxes(box):
    yield box
    for child in getattr(box, "children", ()) or ():
        yield from _boxes(child)


def _page_text(page) -> str:
    return " ".join(box.text for box in _boxes(page._page_box) if getattr(box, "text", None))


def _letterhead(page):
    return next(
        (
            box
            for box in _boxes(page._page_box)
            if getattr(box, "element", None) is not None
            and "report-header" in (box.element.get("class") or "")
        ),
        None,
    )


class TestReportLayoutPagination(TestCase):
    """Each test loops the shipped layouts and names the offender in its message."""

    async def test_letterhead_repeats_on_every_page(self):
        for layout in LAYOUTS:
            document = _render(layout)
            self.assertGreater(
                len(document.pages),
                1,
                f"{layout}: the fixture must span multiple pages or it proves nothing",
            )
            # Assert on the .report-header BOX, not on any text it happens to contain: the
            # layouts print different fields (minimal has no address line), and the company
            # NAME is also printed by the footers, so a text probe would pass on a page with
            # no letterhead at all.
            missing = [
                number
                for number, page in enumerate(document.pages, 1)
                if _letterhead(page) is None
            ]
            self.assertEqual(
                [],
                missing,
                f"{layout}: no letterhead on page(s) {missing}. The header has to sit in the "
                "page frame's <thead> (see .page-frame in report.css) — an ordinary <header> "
                "block in the body is laid out once and never repeats.",
            )

            empty = [
                number
                for number, page in enumerate(document.pages, 1)
                if _letterhead(page).margin_height() <= 0
            ]
            self.assertEqual(
                [], empty, f"{layout}: the letterhead rendered with no height on page(s) {empty}"
            )

    async def test_footer_still_repeats_on_every_page(self):
        """The footers already worked; the header fix changes page geometry, so pin them too."""
        for layout in LAYOUTS:
            document = _render(layout)
            missing = [
                number
                for number, page in enumerate(document.pages, 1)
                if "of" not in _page_text(page)
            ]
            self.assertEqual([], missing, f"{layout}: no page number on page(s) {missing}")

    async def test_letterhead_starts_at_the_paper_margin_on_every_page(self):
        """No dead space above the logo, on any page.

        The first attempt at repeating the header made it a running element in an `@top-*`
        margin box, which meant reserving a fixed band of millimetres for it. A letterhead is
        15mm to 43mm tall depending on whether the company has a logo, an address line,
        contact details, or a name long enough to wrap — so the reservation was sized for the
        tall case and every ordinary document gained ~30mm of white space above its logo. It
        repeated correctly and still looked broken. The height has to come from the header.
        """
        expected = PAPER_MARGIN_MM * MM_TO_PX

        for layout in LAYOUTS:
            document = _render(layout)
            for number, page in enumerate(document.pages, 1):
                header = _letterhead(page)
                self.assertIsNotNone(
                    header, f"{layout}: no .report-header box rendered on page {number}"
                )
                # 1px of slack: sub-pixel rounding, not a layout decision.
                self.assertLess(
                    abs(header.position_y - expected),
                    1.0,
                    f"{layout}: the letterhead starts {header.position_y / MM_TO_PX:.1f}mm "
                    f"down page {number}, but the paper margin is {PAPER_MARGIN_MM}.0mm. "
                    "Anything more is dead space above the logo — the header must take its "
                    "own natural height, not sit inside a fixed reserved band.",
                )
