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
            "invisible. Add `color: var(--theme-primary-foreground, #fff)`:\n  " + "\n  ".join(offenders),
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


# --------------------------------------------------------------------------------------------
# What is drawn ON the primary colour.
#
# A theme's primary can be near-white (the app inverts its accent in dark mode), so whatever
# is painted on a primary fill must come from the role that answers "what goes on primary":
# `--theme-primary-foreground`. Three ways that has failed, all silent — the control renders,
# its state is simply invisible:
#
#   * a component's CSS pairs a primary fill with a literal `#fff`/`white` (a selected
#     calendar day, a primary button, an active pagination page);
#   * Bootstrap draws the switch knob, checkbox tick and radio dot as SVG images with WHITE
#     baked in, and an image cannot read a variable — a switched-on switch was a white pill;
#   * a theme ships a palette whose foreground does not contrast with its primary.
#
# Each has a test below. They read the files on disk, so a theme or module added later is
# covered without registering it anywhere.
# --------------------------------------------------------------------------------------------

CSS_DIR = "fullfinity/modules/core/static/src/css"
BOOTSTRAP_BUNDLES = ("bootstrap.min.css", "bootstrap.rtl.min.css")
BRIDGE = f"{CSS_DIR}/bootstrap-theme-bridge.css"

# The tokens that mean "the colour drawn on a primary fill". The portal and the help centre
# alias it under their own names (both bound to --theme-primary-foreground).
_ON_PRIMARY_TOKENS = ("--theme-primary-foreground", "--portal-accent-fg", "--hc-accent-fg")

# A SOLID primary fill — the value IS the primary variable (not a tint, not a hover shade).
_SOLID_PRIMARY = re.compile(r"^\s*var\(\s*--(?:theme-primary|bs-primary|portal-accent|hc-accent)\s*[,)]")
_BACKGROUND = re.compile(r"(?<![\w-])background(?:-color)?\s*:\s*([^;}]*)")
_COLOUR = re.compile(r"(?<![\w-])color\s*:\s*([^;}]*)")
_RULE = re.compile(r"([^{}]*)\{([^{}]*)\}")

_SVG_URL = re.compile(r'url\("?(data:image/svg\+xml,[^")]*)')
_SVG_COLOUR = re.compile(r"(?:fill|stroke)='(?!none')([^']*)'")
# A colour written as a value rather than read from a variable.
_LITERAL_COLOUR = re.compile(
    r"#[0-9a-f]{3,8}\b|%23[0-9a-f]{3,8}|\brgba?\(\s*\d|\bhsla?\(\s*\d|\b(?:white|black)\b", re.I
)
# Bootstrap's brand blue and its shades, as an SVG attribute spells them.
_BOOTSTRAP_BLUES = (
    "0d6efd", "052c65", "6ea8fe", "0b5ed7", "0a58ca", "3d8bfd",
    "cfe2ff", "031633", "9ec5fe", "084298", "86b7fe",
)
_SIMPLE_SELECTOR = re.compile(r"::?[\w-]+(?:\([^()]*\))?|[.#][\w-]+|\[[^\]]+\]|^[a-z][\w-]*")


def _without_fallbacks(value: str) -> str:
    """`var(--x, #fff)` → `var(--x)`: a fallback is used only when the variable is undefined."""
    previous = None
    while previous != value:
        previous, value = value, re.sub(r"var\(\s*(--[\w-]+)\s*,[^()]*(?:\([^()]*\)[^()]*)*\)", r"var(\1)", value)
    return value


def _subject(selector: str) -> frozenset:
    """The simple selectors of a selector's subject: `.form-switch .x:checked` → {.x, :checked}."""
    return frozenset(_SIMPLE_SELECTOR.findall(re.split(r"\s+|>|\+|~", selector.strip())[-1]))


def _rules(css: str):
    for raw_selector, body in _RULE.findall(css):
        yield " ".join(raw_selector.split()), body


def _declarations(body: str):
    """(property, value) pairs. Data URIs here never contain `;`, so a split is exact."""
    for declaration in body.split(";"):
        prop, sep, value = declaration.partition(":")
        if sep:
            yield prop.strip(), value.strip()


def _css_sources():
    """(rel, css) for every stylesheet a page can load: .css files, <style> in templates, and
    CSS held in template literals by island components. Bootstrap itself and the generated
    bridge are excluded — the Bootstrap test below covers those."""
    root = _repo_root()
    for scan_root in SCAN_ROOTS:
        base = root / scan_root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.suffix not in (".css", ".jinja", ".js") or not path.is_file():
                continue
            if {"node_modules", "dist"} & set(path.parts) or path.name.startswith("bootstrap"):
                continue
            yield path.relative_to(root).as_posix(), path.read_text(errors="ignore")


def _css_rules(text: str):
    """Rules whose selector reads as a CSS selector. JS and Jinja also contain braces; a
    "selector" holding `=`, `;` or a call outside an attribute selector is code, not CSS."""
    for selector, body in _rules(text):
        bare = re.sub(r"\[[^\]]*\]|\([^()]*\)", "", selector.split("*/")[-1]).strip()
        if not bare or re.search(r"[=;`$]|\b(?:const|let|var|return|function|if)\b", bare):
            continue
        yield bare, body


class TestWhatIsDrawnOnPrimary(TestCase):
    async def test_primary_fills_take_the_primary_foreground(self):
        """A rule that fills with the primary colour and sets a text colour uses the
        on-primary role — never a literal, and never another role that happens to match."""
        offenders = []
        for rel, text in _css_sources():
            for selector, body in _css_rules(text):
                if not any(_SOLID_PRIMARY.match(v) for v in _BACKGROUND.findall(body)):
                    continue
                for colour in _COLOUR.findall(body):
                    if not any(token in colour for token in _ON_PRIMARY_TOKENS):
                        offenders.append(f"{rel}: {selector} {{ color: {colour.strip()} }}")
                svg = _SVG_URL.search(body)
                if svg and _SVG_COLOUR.search(svg.group(1)):
                    offenders.append(f"{rel}: {selector} paints a fixed-colour image on primary")

        self.assertEqual(
            offenders,
            [],
            "A primary fill is paired with a foreground that is not the on-primary role. A "
            "theme's primary is near-white in dark mode, so a literal #fff (or a surface "
            "role) disappears on it. Use `color: var(--theme-primary-foreground, #fff)` "
            "(`--portal-accent-fg` in the portal):\n  " + "\n  ".join(offenders),
        )

    async def test_bootstrap_marks_are_redrawn_in_theme_colours(self):
        """Every mark Bootstrap paints as an SVG image over its primary fill (switch knob,
        checkbox tick, indeterminate dash, radio dot) or in its brand blue (focused-switch
        knob, accordion chevron) is restated by the bridge in a form that reads a variable.

        Primary-backed subjects are taken from Bootstrap itself — every rule that paints
        its brand blue as a solid background — so a mark added by a Bootstrap upgrade is
        caught without this test knowing its name.
        """
        root = _repo_root()
        bridge = (root / BRIDGE).read_text()
        restated = {}
        for selector, body in _rules(bridge):
            for prop, value in _declarations(body):
                restated[(selector, prop)] = value
        masked = set(re.findall(r"mask(?:-image)?\s*:\s*var\((--[\w-]+)\)", bridge))

        checked = 0
        offenders = []
        for bundle in BOOTSTRAP_BUNDLES:
            css = (root / CSS_DIR / bundle).read_text()
            over_primary = [
                _subject(part)
                for selector, body in _rules(css)
                if re.search(r"(?:^|;)\s*background-color:\s*#0d6efd|--bs-[\w-]*-bg:\s*#0d6efd", body, re.I)
                for part in selector.split(",")
            ]
            for selector, body in _rules(css):
                for prop, value in _declarations(body):
                    svg = _SVG_URL.search(value)
                    if not svg or not _SVG_COLOUR.search(svg.group(1)):
                        continue
                    colours = " ".join(_SVG_COLOUR.findall(svg.group(1))).lower()
                    blue = any("%23" + b in colours for b in _BOOTSTRAP_BLUES)
                    on_primary = any(
                        subject <= _subject(part) for part in selector.split(",") for subject in over_primary
                    )
                    if not (blue or on_primary):
                        continue
                    checked += 1
                    value_now = restated.get((selector, prop))
                    where = f"{bundle}: {selector} {{ {prop} }}"
                    if value_now is None:
                        offenders.append(f"{where} — not restated by the bridge")
                    elif prop in masked:
                        # Used only as a mask over currentColor: the image's alpha is read,
                        # never its colour. It must still carry no Bootstrap blue.
                        if any("%23" + b in value_now.lower() for b in _BOOTSTRAP_BLUES):
                            offenders.append(f"{where} — mask still carries Bootstrap blue")
                    elif "url(" in value_now or _LITERAL_COLOUR.search(_without_fallbacks(value_now)) or "var(" not in value_now:
                        offenders.append(f"{where} — restated with a fixed colour: {value_now[:80]}")
                    elif on_primary and "var(--theme-primary-foreground" not in value_now:
                        offenders.append(f"{where} — drawn over primary but not in the on-primary role")

        self.assertGreaterEqual(checked, 5, "found too few Bootstrap marks — the scan is not matching")
        self.assertEqual(
            offenders,
            [],
            "Bootstrap paints a mark as an SVG image with its colour baked in, and the theme "
            "bridge leaves it that way. An image cannot read a CSS variable, so on a theme whose "
            "primary is near-white the mark vanishes (a switched-on switch is a white pill). "
            "Redraw it in scripts/generate_theme_bridge.py (MARK_SHAPES / MASK_SHAPES) and "
            "regenerate:\n  " + "\n  ".join(offenders),
        )


# ---- Palettes -------------------------------------------------------------------------------

# WCAG 1.4.11: a UI component's state indicator needs 3:1 against what it sits on.
_MIN_MARK_CONTRAST = 3.0
_ROLE = re.compile(r"--theme-([\w-]+)\s*:\s*([^;]+);")
_HEX = re.compile(r"^#(?:[0-9a-f]{3}|[0-9a-f]{6})$", re.I)


def _luminance(hex_colour: str) -> float:
    value = hex_colour.lstrip("#")
    if len(value) == 3:
        value = "".join(c * 2 for c in value)
    channels = []
    for i in (0, 2, 4):
        c = int(value[i : i + 2], 16) / 255
        channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(a: str, b: str) -> float:
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _block_roles(css: str, selector_pattern: str) -> dict:
    """--theme-* roles declared by every top-level block whose selector matches exactly."""
    roles = {}
    for selector, body in _rules(re.sub(r"/\*.*?\*/", "", css, flags=re.S)):
        # In a template the "selector" also holds the markup before it (`<style> :root`).
        if re.fullmatch(selector_pattern, selector.rsplit(">", 1)[-1].strip()):
            roles.update({k: v.strip() for k, v in _ROLE.findall(body + ";")})
    return roles


def _flat(mapping: dict) -> dict:
    """A settings/variables map's bare roles (`--bs-*` and per-mode maps excluded)."""
    out = {}
    for key, value in (mapping or {}).items():
        if key in ("light", "dark") or not isinstance(value, str):
            continue
        if key.startswith("--theme-"):
            out[key[8:]] = value
        elif not key.startswith("--"):
            out[key] = value
    return out


def _resolve(roles: dict, role: str, depth: int = 0):
    value = (roles.get(role) or "").strip()
    match = re.fullmatch(r"var\(\s*--theme-([\w-]+)\s*(?:,\s*(.+))?\)", value)
    if match and depth < 5:
        return _resolve(roles, match.group(1), depth + 1) or (match.group(2) or "").strip() or None
    return value if _HEX.match(value) else None


def _palettes():
    """(name, roles) for every palette a page can render: the base defaults in light and
    dark, and every shipped theme — with each of its presets — in each mode it supports.

    Composed the way the page cascades: the base `:root` block, the theme's `:root`, the
    variables emitted after it (setting defaults, `css_variables`, a preset); in dark mode
    the base `:root[data-theme="dark"]` block outranks all of those on specificity, and the
    theme's own dark block and dark-mode variables outrank it in turn.
    """
    import yaml

    root = _repo_root()
    base = (root / BASE_TEMPLATE).read_text()
    base_light = _block_roles(base, r":root")
    base_dark = _block_roles(base, r':root\[data-theme="dark"\]')
    yield "base (light)", base_light
    yield "base (dark)", {**base_light, **base_dark}

    for theme_yaml in sorted(
        list(root.glob("fullfinity/modules/*/views/theme.yaml")) + list(root.glob("custom/*/views/theme.yaml"))
    ):
        records = yaml.safe_load(theme_yaml.read_text()) or []
        for theme in (r for r in records if r.get("data_type") == "WebsiteTheme"):
            module_dir = theme_yaml.parent.parent
            css = "".join(
                (module_dir / "static" / rel).read_text()
                for rel in theme.get("css_files") or []
                if (module_dir / "static" / rel).is_file()
            )
            theme_light = _block_roles(css, r":root")
            theme_dark = _block_roles(css, r':root\[data-theme="dark"\]')
            defaults = {
                s["id"]: s["default"]
                for group in theme.get("settings_schema") or []
                for s in group.get("settings") or []
                if s.get("id") and isinstance(s.get("default"), str)
            }
            declared = theme.get("css_variables") or {}
            for preset in theme.get("presets") or [{"name": "Default", "settings": {}}]:
                settings = preset.get("settings") or {}
                emitted = {**_flat(defaults), **_flat(declared), **_flat(settings)}
                light = {
                    **base_light, **theme_light, **emitted,
                    **_flat(declared.get("light")), **_flat(settings.get("light")),
                }
                name = f"{theme.get('identifier')} / {preset.get('name')}"
                yield f"{name} (light)", light
                if theme.get("supports_dark_mode"):
                    yield f"{name} (dark)", {
                        **base_light, **theme_light, **emitted, **base_dark, **theme_dark,
                        **_flat(declared.get("dark")), **_flat(settings.get("dark")),
                    }


class TestPrimaryForegroundContrast(TestCase):
    async def test_every_palette_pairs_primary_with_a_readable_foreground(self):
        """In every palette a page can render, the on-primary colour clears 3:1 on primary.

        This is what makes `--theme-primary-foreground` safe to draw marks and labels with.
        A theme (or a palette preset) that moves its primary must move the foreground with
        it: a light primary under the default white foreground is a switch whose knob, and a
        button whose label, cannot be seen.
        """
        palettes = list(_palettes())
        self.assertGreater(len(palettes), 6, "too few palettes discovered — the audit is passing vacuously")
        offenders = []
        for name, roles in palettes:
            primary, foreground = _resolve(roles, "primary"), _resolve(roles, "primary-foreground")
            if not primary or not foreground:
                offenders.append(f"{name}: primary {roles.get('primary')!r} / foreground "
                                 f"{roles.get('primary-foreground')!r} do not resolve to colours")
                continue
            ratio = _contrast(primary, foreground)
            if ratio < _MIN_MARK_CONTRAST:
                offenders.append(f"{name}: {foreground} on {primary} is {ratio:.2f}:1")
        self.assertEqual(
            offenders,
            [],
            "A palette's on-primary colour does not contrast with its primary, so every switch "
            "knob, tick and primary-button label on it is unreadable. Declare "
            "`primary-foreground` beside `primary` (in the theme's CSS block for that mode, or "
            "in the preset's settings):\n  " + "\n  ".join(offenders),
        )


#: Status fills carry words: a shop card's "Best Seller" and "New", a stock or payment badge.
#: That is small text, so it takes the text threshold, not the 3:1 a mark needs.
_MIN_STATUS_TEXT_CONTRAST = 4.5
_STATUS_ROLES = ("success", "warning", "danger")


class TestStatusForegroundContrast(TestCase):
    async def test_every_palette_pairs_each_status_with_a_readable_foreground(self):
        """In every palette a page can render, each status colour's text clears 4.5:1 on it.

        Nothing fails when it does not: the badge draws, and its label is simply hard to read.
        Three shipped themes had a pair below it (Business's brass "Best Seller" in near-black,
        Crisp's green and amber, Boxy's green), found by a person looking at a screenshot.
        """
        palettes = list(_palettes())
        self.assertGreater(len(palettes), 6, "too few palettes discovered — the audit is passing vacuously")
        offenders = []
        for name, roles in palettes:
            for role in _STATUS_ROLES:
                fill, text = _resolve(roles, role), _resolve(roles, f"{role}-foreground")
                if not fill or not text:
                    offenders.append(f"{name}: {role} {roles.get(role)!r} / foreground "
                                     f"{roles.get(role + '-foreground')!r} do not resolve to colours")
                    continue
                ratio = _contrast(fill, text)
                if ratio < _MIN_STATUS_TEXT_CONTRAST:
                    offenders.append(f"{name}: {role} text {text} on {fill} is {ratio:.2f}:1")
        self.assertEqual(
            offenders,
            [],
            "A palette's status colour and its text do not contrast, so a badge drawn in it "
            "(Best Seller, New, a stock or payment status) is hard to read. Darken the colour or "
            "change its `-foreground` (in the theme's CSS block for that mode, or in the preset's "
            "settings):\n  " + "\n  ".join(offenders),
        )
