# SPDX-License-Identifier: Apache-2.0
"""Guard: a themed page never paints light text on a light surface.

Public pages are Bootstrap markup wearing a runtime-chosen theme, and the two disagree
in ways that are invisible in review — the failure is a badge whose text and background
both land near-white, which reads as an empty pill rather than as a broken page. Two
distinct mistakes produce it, and both are checked here.

**A background remap without a foreground.** We rebind Bootstrap's brand colour to
`--theme-primary`. A dark theme's primary is often near-white, while Bootstrap's `.badge`
defaults its text to white — so `.bg-primary` with no paired `color` is white-on-white.
Every background rule in the base template's remap block must therefore set a colour too.

**A `-subtle` background paired with the raw brand text colour.** Bootstrap intends
`text-*-emphasis` on a `*-subtle` surface; `text-info` on `bg-info-subtle` is 1.68:1 in
light mode — legible enough to survive a glance, which is exactly why it shipped.

Scope, honestly: this is a static scan, so it catches the two mistakes a *template author*
makes. It cannot catch a Bootstrap component whose accent variables we simply haven't
remapped yet (those render Bootstrap blue, not invisible) — for that, and for real
computed-contrast measurement, `tests/contrast_sweep.mjs` drives a browser over the live
site. Source-scanned rather than registry-scanned so it covers every module on disk.
"""

import pathlib
import re

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

BASE_TEMPLATE = "fullfinity/modules/core/templates/web_base_template.jinja"

# Bootstrap's semantic colour families that ship a `-subtle` background and a matching
# `-emphasis` foreground. `primary` is deliberately absent: the base template remaps both
# `.text-primary` and `.bg-primary-subtle` onto theme variables, so that pair is resolved
# by our own CSS rather than by Bootstrap's palette.
SUBTLE_FAMILIES = ("success", "info", "warning", "danger", "secondary")

# `bg-<family>-subtle` … `text-<family>` on one element, where the text class is NOT the
# `-emphasis` variant. Both orders occur in real templates, so match either arrangement.
_SUBTLE_MISPAIR = re.compile(
    r"bg-(" + "|".join(SUBTLE_FAMILIES) + r")-subtle\b[^\"'>]*?\btext-\1\b(?!-emphasis)"
    r"|text-(" + "|".join(SUBTLE_FAMILIES) + r")\b(?!-emphasis)[^\"'>]*?\bbg-\2-subtle\b"
)


def _repo_root() -> pathlib.Path:
    # tests/ -> core/ -> modules/ -> fullfinity/ -> repo root
    return pathlib.Path(__file__).resolve().parents[4]


def _jinja_files():
    root = _repo_root()
    for scan_root in SCAN_ROOTS:
        base = root / scan_root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.jinja")):
            yield path, path.relative_to(root).as_posix()


class TestWebThemeContrast(TestCase):
    async def test_subtle_backgrounds_use_emphasis_text(self):
        """A `*-subtle` background carries `text-*-emphasis`, not the raw brand colour."""
        offenders = []
        for path, rel in _jinja_files():
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                if _SUBTLE_MISPAIR.search(line):
                    offenders.append(f"{rel}:{lineno}")

        self.assertEqual(
            offenders,
            [],
            "A `bg-<family>-subtle` surface is paired with the raw `text-<family>` brand "
            "colour, which is ~1.7:1 in light mode. Use the `-emphasis` variant "
            "(e.g. `bg-info-subtle text-info-emphasis`), which Bootstrap darkens for light "
            "mode and lightens for dark:\n  " + "\n  ".join(offenders),
        )

    async def test_background_remaps_pair_a_foreground(self):
        """Every `.bg-*` rule in the base remap block sets a colour alongside it."""
        source = (_repo_root() / BASE_TEMPLATE).read_text()

        # Only SOLID brand backgrounds need an inline foreground: they cover the element
        # completely, so whatever text colour Bootstrap defaults to has to be overridden.
        # A `-subtle` tint is deliberately exempt — it is paired with a `text-*` class at
        # the call site (and `test_subtle_backgrounds_use_emphasis_text` covers that half).
        offenders = []
        for match in re.finditer(r"(\.bg-[\w-]+)\s*\{([^}]*)\}", source):
            selector, body = match.group(1), match.group(2)
            if not re.search(r"background-color:\s*var\(--theme-primary", body):
                continue
            if not re.search(r"(?<!-)\bcolor:", body.replace("background-color:", "")):
                offenders.append(selector)

        self.assertEqual(
            offenders,
            [],
            "A background remap in web_base_template.jinja paints `--theme-primary` "
            "without setting a paired foreground. A dark theme's primary is near-white "
            "and Bootstrap defaults badge text to white, so the element renders "
            "invisible. Add `color: var(--theme-on-primary, var(--theme-background, "
            "#fff))`:\n  " + "\n  ".join(offenders),
        )

    async def test_theme_switch_drives_bootstrap_too(self):
        """`data-theme` and `data-bs-theme` move together, everywhere the scheme flips.

        `--theme-*` variables only style our own CSS. Bootstrap's components carry their
        own light-mode surfaces (accordion active band, list-group, `.bg-light`, the
        `*-subtle` tints) and read `data-bs-theme`. Set only the former and every one of
        those stays light on a dark page.
        """
        root = _repo_root()
        # Both places a colour scheme is applied: the pre-paint script (before first
        # paint, so there is no flash) and the island that owns the toggle at runtime.
        sources = {
            BASE_TEMPLATE: (root / BASE_TEMPLATE).read_text(),
            "fullfinity/modules/website/static/src/js/components.js": (
                root / "fullfinity/modules/website/static/src/js/components.js"
            ).read_text(),
        }

        for rel, source in sources.items():
            theme_writes = len(re.findall(r"""setAttribute\(\s*['"]data-theme['"]""", source))
            bs_writes = len(re.findall(r"""setAttribute\(\s*['"]data-bs-theme['"]""", source))
            self.assertEqual(
                theme_writes,
                bs_writes,
                f"{rel} sets data-theme {theme_writes}x but data-bs-theme {bs_writes}x. "
                "Every site that applies a colour scheme must set both, or Bootstrap's "
                "components stay in light mode while the page goes dark.",
            )
            self.assertGreater(
                bs_writes, 0, f"{rel} no longer applies a colour scheme at all."
            )

    async def test_primary_subtle_mixes_toward_a_theme_surface(self):
        """The primary-subtle tint mixes toward the theme's surface, never a literal white.

        Mixing 12% of a near-white dark-theme primary into `#fff` yields a near-white chip.
        """
        source = (_repo_root() / BASE_TEMPLATE).read_text()
        match = re.search(r"\.bg-primary-subtle\s*\{([^}]*)\}", source)
        self.assertIsNotNone(match, "`.bg-primary-subtle` remap is missing from the base template.")

        body = match.group(1)
        # The mix's first argument is itself a `var(--theme-primary, #1a1a1a)`, so the
        # pattern has to step over one level of nested parens to reach the second colour.
        self.assertIsNone(
            re.search(r"color-mix\((?:[^()]|\([^()]*\))*,\s*#(?:fff|ffffff)\s*\)", body),
            "`.bg-primary-subtle` mixes toward a hardcoded #fff, so on a dark theme the "
            "tint lands near-white while `.text-primary` is also near-white. Mix toward "
            "`var(--theme-surface, #fff)` instead.",
        )
