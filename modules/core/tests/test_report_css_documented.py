# SPDX-License-Identifier: Apache-2.0
"""Every class `report.css` defines has to be findable in the report docs.

A report body is authored against a vocabulary the developer cannot inspect: they get
compiled assets, not the stylesheet, so an undocumented class does not exist as far as they
are concerned. The page drifted to documenting roughly a fifth of the file — `.section-heading`,
the role the whole theming contract is built on, was missing — which is how four different
reports each ended up hand-rolling a section row instead of using one shared role.

Docs pages don't rot loudly, so this test is the thing that notices: add a class to
`report.css` without adding it to the class list in `guides/reports.md` and the build fails.

The reverse direction is deliberately NOT enforced — the docs legitimately mention classes
that live in a layout template rather than in `report.css` (`.header-row`, `.page-footer-left`).
"""

import re
from pathlib import Path

from fullfinity.engine.reports import get_static_path
from fullfinity.engine.testing import TestCase

DOCS = Path(__file__).resolve().parents[4] / "docs/src/content/docs/guides/reports.md"

# The only shorthand the docs are allowed: a numeric SCALE the page states once ("`.mt-` and
# the same 0–5 scale"), where spelling out 42 near-identical cells would help nobody. Anything
# with a distinct name — every colour, variant and role — must appear verbatim, so a new
# `.alert-critical` or `.card-info` cannot slip in behind a wildcard.
FAMILIES = (
    r"^(m|p)(t|b|s|e|x|y)?-(0|1|2|3|4|5|auto)$",
    r"^col-(auto|[0-9]{1,2})$",
    r"^(top|bottom|start|end)-(0|50|100)$",
    r"^(w|h)-(25|50|75|100|auto)$",
    r"^gap-[0-5]$",
)

# Classes a report body never writes: layout-owned chrome, engine-injected overlays, and the
# structural hooks the framework itself emits.
INTERNAL = {
    "page-footer-rule",  # layouts position it; report.css only paints it
    "report-watermark",  # injected by the engine, documented under Watermarks
    "inline",            # only ever `.field.inline`, documented with the role
    "bi",                # the Bootstrap Icons base class, documented with the icons row
}


def _stylesheet_classes() -> set[str]:
    """Class names in report.css SELECTORS (not in declaration values — a font url contains
    `.woff2`, which is not a class)."""
    css = Path(get_static_path(), "css", "report.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"@font-face\s*\{[^}]*\}", "", css, flags=re.S)
    found = set()
    for rule in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        found.update(re.findall(r"\.([a-zA-Z][\w-]*)", rule.group(1)))
    return {c for c in found if not c.startswith("bi-")} - INTERNAL


class TestReportCssDocumented(TestCase):
    async def test_every_class_is_documented(self):
        docs = DOCS.read_text(encoding="utf-8")
        documented = set(re.findall(r"`\.([a-zA-Z][\w-]*)", docs))

        missing = [
            name
            for name in sorted(_stylesheet_classes())
            if name not in documented
            and not any(re.match(pattern, name) for pattern in FAMILIES)
        ]

        self.assertEqual(
            [],
            missing,
            "these classes exist in static/css/report.css but are not in the class list in "
            f"docs/src/content/docs/guides/reports.md: {', '.join(missing)} — a class a "
            "third-party developer cannot look up may as well not exist, and they cannot "
            "read the stylesheet (we ship compiled assets). Add it to the table, or to "
            "INTERNAL in this test if a report body must never write it.",
        )
