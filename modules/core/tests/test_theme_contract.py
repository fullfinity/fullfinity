# SPDX-License-Identifier: Apache-2.0
"""Every shipped theme must satisfy the theme role contract.

A theme's variables were private for as long as nothing but its own CSS read them: each
theme was authored and eyeballed against its own website, so internal consistency was
enough and the names could mean whatever that theme wanted. The portal is the first real
consumer — it reads `--theme-surface` and needs it to mean one thing — and the moment it
did, three themes disagreed:

  * `--theme-surface` was a raised card in one theme and a recessed section band in
    another, so a consumer trusting "surface is elevated" drew cards darker than the page.
  * All three declared a webfont that never loaded.
  * Two wrote fully-prefixed keys that the injector prefixed again, so their entire
    declared palette resolved to variables nothing reads.

None of that was catchable by reading one theme. This test reads them all and asserts the
contract holds, so a fourth theme cannot quietly invent its own vocabulary.

Run: ./fullfinity-server -c config.yaml test --module core -k theme_contract
"""

import glob
import os
import re

import yaml

from fullfinity.engine.testing import TestCase


# The structural roles a consumer may rely on. `surface` is the RAISED card and `band` the
# tinted strip inside it — the distinction two themes collapsed into one token.
REQUIRED_ROLES = ("background", "surface", "band", "border", "text", "primary")

_MODULES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _relative_luminance(hex_color: str) -> float:
    value = hex_color.lstrip("#")
    if len(value) == 3:
        value = "".join(c * 2 for c in value)
    channels = []
    for i in (0, 2, 4):
        c = int(value[i : i + 2], 16) / 255
        channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    r, g, b = channels
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: str, b: str) -> float:
    high, low = sorted((_relative_luminance(a), _relative_luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


_HEX = re.compile(r"^#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?$")
# A CSS length, or the keyword that means "not boxed".
_WIDTH = re.compile(r"^(none|\d+(\.\d+)?(px|rem|em|ch|vw|%))$")
# Role names may carry hyphens (`primary-foreground`, `radius-lg`): stopping at one misreads
# the role as a different one, or skips it.
_VAR = re.compile(r"--theme-([a-z0-9_-]+)\s*:\s*([^;]+);")
_READ = re.compile(r"var\(\s*--theme-([a-z0-9_-]+)")


def _roles_from_css_block(css: str, selector: str) -> dict:
    """The --theme-* declarations inside the first matching top-level block."""
    start = css.find(selector)
    if start == -1:
        return {}
    open_brace = css.find("{", start)
    close_brace = css.find("}", open_brace)
    if open_brace == -1 or close_brace == -1:
        return {}
    return {m.group(1): m.group(2).strip() for m in _VAR.finditer(css[open_brace:close_brace])}


def _normalise(key: str) -> str:
    """Both spellings a theme may use for a role resolve to the role name."""
    return key[8:] if key.startswith("--theme-") else key


def _discover_themes() -> list:
    """(identifier, theme.yaml dict, main.css text) for every shipped theme module."""
    found = []
    for path in sorted(glob.glob(os.path.join(_MODULES_DIR, "website_*_theme", "views", "theme.yaml"))):
        module_dir = os.path.dirname(os.path.dirname(path))
        with open(path, "r", encoding="utf-8") as fh:
            records = yaml.safe_load(fh) or []
        theme = next((r for r in records if r.get("data_type") == "WebsiteTheme"), None)
        if not theme:
            continue
        css = ""
        for css_rel in theme.get("css_files") or []:
            css_path = os.path.join(module_dir, "static", css_rel)
            if os.path.exists(css_path):
                with open(css_path, "r", encoding="utf-8") as fh:
                    css += fh.read()
        found.append((os.path.basename(module_dir), theme, css))
    return found


class TestThemeContract(TestCase):
    """Static audit of the shipped themes — no database needed, so a broken theme fails
    fast and names itself."""

    def _palettes(self, theme: dict, css: str) -> dict:
        """Effective {mode: {role: value}}, composed the way a page composes them: the
        theme's own CSS first, then its declared variables, which are injected after it."""
        declared = {
            _normalise(k): v
            for k, v in (theme.get("css_variables") or {}).items()
            if not k.startswith("--") or k.startswith("--theme-")
        }
        light = {**_roles_from_css_block(css, ":root"), **declared}
        modes = {"light": light}
        if theme.get("supports_dark_mode"):
            dark_css = _roles_from_css_block(css, '[data-theme="dark"]')
            if dark_css:
                modes["dark"] = {**light, **dark_css}
        return modes

    def test_shipped_themes_declare_every_required_role(self):
        themes = _discover_themes()
        self.assertTrue(themes, "no shipped themes discovered — the audit would pass vacuously")
        for identifier, theme, css in themes:
            for mode, roles in self._palettes(theme, css).items():
                missing = [r for r in REQUIRED_ROLES if not roles.get(r)]
                self.assertFalse(
                    missing,
                    f"{identifier} ({mode}) declares no {missing}. A consumer reading a role "
                    f"the theme never defines falls back to the neutral default, so the page "
                    f"renders half-themed. Declare it in the theme's CSS or css_variables.",
                )

    def test_card_is_never_darker_than_the_page(self):
        """`surface` is the RAISED card, so it is never darker than `background`.

        This is the defect the portal exposed: three themes shipped an inverted pair, and
        cards rendered as if pressed into the page instead of lifted off it.
        """
        for identifier, theme, css in _discover_themes():
            for mode, roles in self._palettes(theme, css).items():
                page, card = roles.get("background"), roles.get("surface")
                if not (page and card and _HEX.match(page) and _HEX.match(card)):
                    continue
                self.assertGreaterEqual(
                    round(_relative_luminance(card), 4),
                    round(_relative_luminance(page), 4),
                    f"{identifier} ({mode}): surface {card} is darker than background {page}. "
                    f"'surface' means the raised card — if this value is a tinted section "
                    f"strip, it belongs in 'band' and the card needs its own value.",
                )

    def test_body_text_is_readable_on_a_card(self):
        """Text lands on cards constantly, so that pair must clear WCAG AA."""
        for identifier, theme, css in _discover_themes():
            for mode, roles in self._palettes(theme, css).items():
                text, card = roles.get("text"), roles.get("surface")
                if not (text and card and _HEX.match(text) and _HEX.match(card)):
                    continue
                ratio = _contrast(text, card)
                self.assertGreaterEqual(
                    round(ratio, 2),
                    4.5,
                    f"{identifier} ({mode}): text {text} on surface {card} is {ratio:.2f}:1, "
                    f"below the 4.5:1 needed for body copy.",
                )

    def test_roles_are_declared_by_bare_name(self):
        """A theme role is declared by its bare name — `background`, not `--theme-background`.

        Both spellings render correctly (a key that is already a custom property is emitted
        verbatim), so this is not about breakage; it is about there being ONE way to write a
        theme. Only genuinely non-role custom properties — Bootstrap's `--bs-*` — keep a
        prefix, because those are not ours to rename.
        """
        for identifier, theme, _css in _discover_themes():
            offenders = [k for k in (theme.get("css_variables") or {}) if k.startswith("--theme-")]
            self.assertFalse(
                offenders,
                f"{identifier} declares roles as {offenders[:3]}. Use the bare role name "
                f"({_normalise(offenders[0]) if offenders else 'background'}); the --theme- "
                f"prefix is added when the variable is emitted.",
            )


class TestEverySettingIsWiredToSomething(TestCase):
    """A setting's `id` IS the variable it writes: id `band` emits `--theme-band`.

    There is no translation layer, and that is the point — where the two names were allowed
    to drift, the control silently did nothing. The builder rendered it, the value saved, the
    page never moved, and the only way to discover it was to change the control and stare at
    the page. Twelve controls across four themes were dead this way at once:

      * `heading`/`body` emitted `--theme-heading`, while the CSS read `--theme-heading_font`
      * `gutter` was read by exactly one theme
      * `border_radius` was read by exactly one theme

    So this audit replaces the eyeball: a setting counts as wired if the theme's own CSS
    reads `--theme-<id>`, or a surface that renders for every theme does. Nothing else
    counts — in particular ANOTHER theme's CSS does not, which is what made this look fine
    on a naive grep.
    """

    # Settings that legitimately drive something other than a CSS variable of their own name.
    # Each needs a reason, and the reason has to be a mechanism, not a promise.
    _NON_CSS_SETTINGS = {
        # Selected in the builder, resolved to a section-template record by the renderer.
        "header_style",
        "footer_style",
    }

    def _shared_surface_reads(self) -> set:
        """Variables read by surfaces that render regardless of theme: the shell, the portal,
        the chrome and section templates, module islands."""
        text = ""
        for pattern in (
            os.path.join("*", "templates", "*.jinja"),
            os.path.join("*", "static", "src", "js", "*.js"),
        ):
            for path in glob.glob(os.path.join(_MODULES_DIR, pattern)):
                if "_theme" in os.path.basename(os.path.dirname(os.path.dirname(path))):
                    continue  # a theme's own templates are not a shared surface
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    text += fh.read()
        return set(_READ.findall(text))

    def test_no_theme_offers_a_setting_that_moves_nothing(self):
        shared = self._shared_surface_reads()
        dead = []
        for identifier, theme, css in _discover_themes():
            own = set(_READ.findall(css))
            for group in theme.get("settings_schema") or []:
                for setting in group.get("settings") or []:
                    key = setting.get("id")
                    if not key or key in self._NON_CSS_SETTINGS:
                        continue
                    if key not in own and key not in shared:
                        dead.append(f"{identifier} > {group.get('name')} > {key}")
        self.assertFalse(
            dead,
            "these settings are offered in the builder but nothing reads the variable they "
            "write, so changing them does nothing:\n  "
            + "\n  ".join(dead)
            + "\nEither read var(--theme-<id>) in the theme's CSS, or remove the setting. A "
            "control that silently does nothing is worse than one that isn't there.",
        )

    def test_the_shared_surface_scan_finds_something(self):
        """Guards the audit itself: if the glob stopped matching, everything above would pass
        by finding no readers to compare against — the failure mode of every scan-based test."""
        shared = self._shared_surface_reads()
        self.assertIn(
            "background", shared,
            "the shared-surface scan read no --theme-background — the audit above is "
            "passing vacuously and would not catch a dead setting",
        )


class TestPresetsMoveTheWholePalette(TestCase):
    """A palette preset must not leave a coloured role behind.

    Prime hardcoded its footer to Evergreen's deep green, so picking Harbour (petrol blue) or
    Clay (terracotta) recoloured every surface on the page except the footer, which went on
    belonging to a different theme. Nothing failed — the page rendered, the contrast was fine,
    and only a human looking at the bottom of the page could see it. Crisp had four smaller
    versions of the same thing (blue-grey muted text under an olive-green preset).

    A role passes by doing one of three things: deriving from the palette (`var()` /
    `color-mix()`), being moved by the presets themselves, or being colourless enough that it
    reads correctly under any of them. Anything else is a fixed colour a preset cannot reach.
    """

    #: Roles whose colour is a convention rather than a palette choice. A rating star is
    #: amber everywhere; recolouring it to the site's green would read as a broken rating.
    #: Status colours are the same argument — red means danger on every palette.
    _CONVENTIONAL = {"success", "warning", "danger", "error", "info", "secondary"}

    #: Below this, a colour is close enough to grey/white/black to sit under any palette.
    #: (Saturation weighted by distance from pure white/black, so #fafafa scores ~0.)
    _COLOURLESS = 0.12

    def _chroma(self, value):
        import colorsys
        import re as _re

        # Only a colour is judged as one: a font weight (`700`) or a length is not a hex
        # triplet just because its digits happen to parse as one.
        value = value.strip()
        if not value.startswith("#"):
            return None
        raw = value[1:]
        if len(raw) == 3:
            raw = "".join(ch * 2 for ch in raw)
        if len(raw) != 6 or not _re.fullmatch(r"[0-9a-fA-F]{6}", raw):
            return None
        r, g, b = (int(raw[i:i + 2], 16) / 255 for i in (0, 2, 4))
        _, lightness, saturation = colorsys.rgb_to_hls(r, g, b)
        return saturation * (1 - abs(2 * lightness - 1))

    def test_no_preset_leaves_a_coloured_role_behind(self):
        themes = _discover_themes()
        self.assertTrue(themes, "no shipped themes discovered — the audit would pass vacuously")

        stranded = []
        for identifier, theme, css in themes:
            presets = theme.get("presets") or []
            if len(presets) < 2:
                continue  # nothing to switch between; a fixed colour cannot be left behind

            moved = set()
            for preset in presets:
                for key, value in (preset.get("settings") or {}).items():
                    # A preset may declare per-mode blocks (light/dark) instead of flat roles.
                    moved |= set(value) if isinstance(value, dict) else {key}

            for role, value in _roles_from_css_block(css, ":root").items():
                if role in self._CONVENTIONAL or role in moved:
                    continue
                if "var(" in value or "color-mix" in value:
                    continue
                chroma = self._chroma(value)
                if chroma is None or chroma < self._COLOURLESS:
                    continue
                stranded.append(f"{identifier}.{role} = {value.strip()} (chroma {chroma:.2f})")

        self.assertFalse(
            stranded,
            "a coloured role is fixed in the theme's CSS and no preset moves it, so switching "
            f"palette leaves it behind: {stranded}"
            "\nDerive it (var(--theme-…) / color-mix), set it in every preset, or — if its "
            "colour is a convention rather than a palette choice — add it to _CONVENTIONAL "
            "with the reason.",
        )


class TestThemeChromeDefaults(TestCase):
    """A theme must default to chrome it actually styles.

    A theme names a `default_header`/`default_footer`, and a fresh site adopts them. Three of
    the four shipped themes named a BASE variant while shipping — and styling — a chrome
    template of their own: Prime's phone-and-hours footer, Crisp's and Obsidian's column
    footers were all reachable only by picking another variant in the builder, and every new
    site rendered base markup carrying none of the class hooks (.footer-brand, .footer-links,
    .footer-bottom) the theme's CSS targets.

    Nothing failed: the page rendered, the footer worked, and it simply looked like a
    different theme's footer glued to the bottom. Which is why this is a test.
    """

    def _chrome_overrides(self, module_dir: str) -> dict:
        """{slot: {identifier}} for the chrome variants this theme ships itself.

        Keyed on the template's declared `slot`, which is what every picker and the renderer
        resolve chrome by. `category` is the palette's grouping and cannot answer this: it is
        a closed list no third-party template can join, and a template that merely sits on
        the "Footer" shelf is not thereby usable as one.
        """
        path = os.path.join(module_dir, "templates", "section_templates.yaml")
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as fh:
            records = yaml.safe_load(fh) or []
        overrides = {}
        for record in records:
            if record.get("data_type") != "WebsiteSectionTemplate":
                continue
            slot = record.get("slot")
            if slot in ("Header", "Footer"):
                overrides.setdefault(slot, set()).add(record.get("identifier"))
        return overrides

    def test_a_theme_defaults_to_chrome_it_ships(self):
        themes = _discover_themes()
        self.assertTrue(themes, "no shipped themes discovered — the audit would pass vacuously")

        wrong = []
        for identifier, theme, _css in themes:
            module_dir = os.path.join(_MODULES_DIR, identifier)
            overrides = self._chrome_overrides(module_dir)
            for slot, key in (("Header", "default_header"), ("Footer", "default_footer")):
                shipped = overrides.get(slot) or set()
                chosen = theme.get(key)
                # A theme that ships no variant of its own is choosing a base one on purpose:
                # headers are shared across the pack set, and that is the design.
                if shipped and chosen not in shipped:
                    wrong.append(
                        f"{identifier}.{key} = {chosen!r}, but this theme ships and styles "
                        f"{sorted(shipped)}"
                    )

        self.assertFalse(
            wrong,
            "a theme defaults to chrome it does not style, so a fresh site renders base "
            f"markup its CSS never targets: {wrong}",
        )


class TestRadiusScale(TestCase):
    """The Border Radius control moves ONE variable; everything rounded derives from it.

    Two ways this went wrong at once, both silent:

      * Section markup hard-coded 167 literal radii (`border-radius: 10px`), so those
        elements never moved no matter what the control was set to — the control appeared to
        work, because the handful of things the theme's CSS styled did change.
      * One theme ran the derivation backwards: a fixed ladder, with `border_radius` defined
        AS one of its rungs. Setting it moved the few declarations reading it directly and
        left the ladder — and therefore every section using the ladder — untouched.

    A literal is still legitimate for a shape that is not on the scale: `50%` is a circle,
    and `0` is a deliberate square. Those are exempt; nothing else is.
    """

    _SCALE = re.compile(r"var\(\s*--theme-(radius[a-z0-9-]*)\s*\)")
    # A radius that is not a point on the scale. A circle stays a circle at every setting.
    _EXEMPT = re.compile(r"border-radius:\s*(?:50%|0)\s*[;\"'}!]")
    _LITERAL = re.compile(r"border-radius:\s*[0-9][0-9.]*(?:px|rem|em)")

    def _theme_templates(self) -> list:
        return glob.glob(os.path.join(_MODULES_DIR, "website*", "templates", "*.jinja"))

    def test_section_markup_uses_the_scale_not_literal_radii(self):
        offenders = []
        for path in sorted(self._theme_templates()):
            with open(path, "r", encoding="utf-8") as fh:
                text = fh.read()
            found = self._LITERAL.findall(text)
            if found:
                rel = os.path.relpath(path, _MODULES_DIR)
                offenders.append(f"{rel}: {', '.join(sorted(set(found))[:4])}")
        self.assertFalse(
            offenders,
            "these templates hard-code a radius, so the Border Radius setting cannot move "
            "them:\n  " + "\n  ".join(offenders[:12])
            + "\nUse a rung of the scale (var(--theme-radius-lg) etc). `50%` for a circle "
            "and `0` for a deliberate square are the only literals that belong here.",
        )

    def test_every_rung_a_template_references_is_defined_by_every_theme(self):
        """An undefined variable makes `border-radius` invalid, and the element renders
        SQUARE — a failure that looks like a design choice rather than a missing value."""
        used = set()
        for path in self._theme_templates():
            with open(path, "r", encoding="utf-8") as fh:
                used.update(self._SCALE.findall(fh.read()))
        self.assertTrue(used, "no template references the radius scale — audit is vacuous")
        for identifier, _theme, css in _discover_themes():
            defined = set(re.findall(r"--theme-(radius[a-z0-9-]*)\s*:", css))
            missing = sorted(used - defined)
            self.assertFalse(
                missing,
                f"{identifier} defines no {missing} — a section referencing it resolves to "
                f"nothing, so border-radius is dropped and the element renders square",
            )

    def test_the_scale_derives_from_the_setting(self):
        """Otherwise the control moves only whatever reads `border_radius` by name, and the
        ladder — which is what section markup actually uses — stays put."""
        for identifier, _theme, css in _discover_themes():
            rungs = re.findall(r"--theme-(radius[a-z0-9-]*)\s*:\s*([^;]+);", css)
            self.assertTrue(rungs, f"{identifier} defines no radius scale")
            derived = [name for name, value in rungs if "--theme-border_radius" in value]
            self.assertEqual(
                len(derived), len(rungs),
                f"{identifier} has {len(rungs) - len(derived)} radius rung(s) that do not "
                f"derive from --theme-border_radius, so the Border Radius setting cannot "
                f"move them: {sorted(set(n for n, v in rungs) - set(derived))}",
            )


class TestDesignValuesAreTokens(TestCase):
    """Every design value in a theme belongs to that theme's scale, not to the markup.

    The Border Radius setting was the demonstration: it moved one variable correctly, and 210
    hard-coded radii in section markup ignored it — so the control looked half-broken and the
    only way to find out was to click it and compare screenshots. Radius was not special.
    The same audit across every dimension found 128 literal shadows and 134 literal
    transitions, all of which would have behaved identically: a theme switch changes the
    ladder, and anything hard-coded stays where it was.

    This is a whole-surface count rather than a spot check, so the answer to "what else is
    inconsistent" is a number this test prints instead of something a person discovers.

    Deliberate exemptions, each because the value is NOT a point on any theme's scale:
      * `50%` — a circle. Avatars and icon bubbles are round at every radius setting.
      * `0` — a deliberate square.
      * white / black / transparent-black — scrims and overlays over photography.
      * `tv.<role> or '#hex'` — the FALLBACK for a theme variable, which must be a literal.
      * a rating star's gold — a convention, and no theme role means "rating".
    """

    # `(?<![\w-])` keeps each pattern to a real CSS declaration and off the custom property
    # that DEFINES the scale. A ladder rung must hold a literal — `--theme-transition: 0.15s
    # ease` is the definition of the token, not a violation of it. Without this guard the
    # audit demanded that every definition become `var()`, and obliging it produced
    # `--theme-transition: var(--theme-transition)`: a circular custom property, which is
    # invalid, so every rule using it silently lost its transition.
    _CHECKS = (
        ("border-radius", r"(?<![\w-])border-radius\s*:\s*([0-9][0-9.]*(?:px|rem|em))", None, 0),
        # 0-blur "shadows" are hairline rules drawn from --theme-border, not depth.
        ("box-shadow", r"(?<![\w-])box-shadow\s*:\s*([^;\"'}]+)",
         r"^\s*(none|var\(|inherit|[-0-9. ]+px\s+var)", 3),
        ("transition", r"(?<![\w-])transition\s*:\s*([^;\"'}]+)", r"^[^0-9]*$", 0),
        ("colour", r"(?<!-)\b(?:color|background|background-color|border-color|fill|stroke)"
                   r"\s*:\s*(#[0-9a-fA-F]{3,8}|rgba?\([^)]*\))",
         r"^(#fff|#ffffff|#000|#000000|rgba?\(\s*0,\s*0,\s*0|rgba?\(\s*255)", 8),
        ("font-family", r"font-family\s*:\s*([^;\"'}]+)", r"^\s*var\(", 0),
    )

    def _sources(self) -> list:
        return sorted(
            glob.glob(os.path.join(_MODULES_DIR, "website*", "templates", "*.jinja"))
            + glob.glob(os.path.join(_MODULES_DIR, "website_*_theme", "static", "css", "*.css"))
        )

    def test_no_dimension_regresses_past_its_known_exemptions(self):
        """A budget, not a ban: each dimension carries the exact number of literals that were
        judged legitimate. Adding one fails, so a new hard-coded value has to be argued for
        (and the budget lowered) rather than slipping in unnoticed."""
        sources = self._sources()
        self.assertTrue(sources, "no theme sources found — this audit would pass vacuously")
        for label, pattern, exempt, budget in self._CHECKS:
            found = []
            for path in sources:
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    for value in re.findall(pattern, fh.read()):
                        value = value if isinstance(value, str) else value[-1]
                        if exempt and re.match(exempt, value.strip()):
                            continue
                        found.append(f"{os.path.relpath(path, _MODULES_DIR)}: {value.strip()[:44]}")
            self.assertLessEqual(
                len(found), budget,
                f"{len(found)} hard-coded {label} value(s), budget {budget}. These do not "
                f"follow the theme, so a theme switch or a settings change leaves them "
                f"behind:\n  " + "\n  ".join(sorted(set(found))[:10])
                + f"\nUse the theme's scale (var(--theme-{label.split('-')[0]}...)); if the "
                f"value genuinely is not on any scale, lower the budget deliberately and say "
                f"why in this test's docstring.",
            )


class TestOnlyTheShellSizesThePage(TestCase):
    """One place decides how tall a page is, and it is the shell.

    The shell is a flex column: `min-height: 100vh` on the body, `flex: 1` on <main>. That
    already makes main fill the viewport minus the header and footer — the sticky-footer
    layout, solved once.

    A surface that adds its own `min-height: 100vh` INSIDE main therefore overflows by
    exactly the chrome height. Nothing looks wrong at rest: the page simply scrolls a little
    when it has nothing to scroll to, and the symptom only appears once a header is sticky or
    fixed, at which point it slides over the first heading and clips it. That is how it
    shipped on the portal, on pages with a screenful of blank space below the content.

    A deliberately full-screen HERO is a different thing — it is sized to the viewport on
    purpose and lives in a section, not in a surface's page wrapper — so this audit covers
    the shell and the surface stylesheets, not section templates.
    """

    def test_no_surface_stylesheet_restates_the_viewport_height(self):
        sources = [os.path.join(_MODULES_DIR, "portal", "templates", "portal_styles.jinja")]
        sources += glob.glob(os.path.join(_MODULES_DIR, "website_*_theme", "static", "css", "*.css"))
        offenders = []
        for path in sources:
            if not os.path.exists(path):
                continue
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    if re.search(r"min-height:\s*100vh", line) and not line.lstrip().startswith(("/*", "*")):
                        offenders.append(f"{os.path.relpath(path, _MODULES_DIR)}: {line.strip()[:70]}")
        self.assertFalse(
            offenders,
            "these restate the viewport height inside the shell's flex column, so the page "
            "overflows by the header+footer height and a sticky header clips the first "
            "heading:\n  " + "\n  ".join(offenders)
            + "\nThe shell already sizes main with flex: 1 — drop the min-height.",
        )

    def test_the_shell_still_provides_the_layout_this_relies_on(self):
        """Guards the rule above: if the shell stopped being a flex column, surfaces WOULD
        need their own height and this audit would be wrong rather than merely unnecessary."""
        shell = os.path.join(_MODULES_DIR, "core", "templates", "web_base_template.jinja")
        with open(shell, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("min-height: 100vh", content, "the shell no longer sizes the body")
        self.assertIn("flex: 1", content, "the shell no longer stretches <main>")


class TestPinnedHeaderPublishesItsHeight(TestCase):
    """Anything else that sticks has to know how much of the viewport the header takes.

    A header that stays on screen covers the top of the page. Nothing published that number,
    so every sticky element offset itself from the VIEWPORT and spent each scroll underneath
    the header — the portal's document menu stuck 1rem from the top and was permanently
    half-hidden behind it.

    The measurement must key on the COMPUTED position, not on a class. Three of the four
    shipped themes pin the header in their own CSS (`header { position: sticky }`) and never
    use Bootstrap's `.sticky-top`, so a class-based check reports zero for them — the bug
    would have survived on the themes most sites actually run.
    """

    _SHELL = os.path.join(_MODULES_DIR, "core", "templates", "web_base_template.jinja")

    def _shell(self) -> str:
        with open(self._SHELL, "r", encoding="utf-8") as fh:
            return fh.read()

    def test_the_shell_publishes_the_header_height(self):
        self.assertIn(
            "--theme-header_height", self._shell(),
            "the shell no longer publishes the header height — every sticky element goes "
            "back to guessing its offset from the viewport",
        )

    def test_the_measurement_keys_on_computed_position_not_a_class(self):
        content = self._shell()
        self.assertIn(
            "getComputedStyle", content,
            "the header-height measurement no longer asks the browser what is pinned; a "
            "class-based check misses every theme that pins its header in its own CSS",
        )

    def test_the_measurement_takes_the_tallest_pinned_element(self):
        """The first pinned element found is not the one covering the page.

        Three themes pin the <header> wrapper in their own CSS while the transparent header
        style pins the nav INSIDE it with .fixed-top. A fixed child is out of flow, so the
        sticky wrapper measures zero — and a loop that stopped at the first match published
        0px for that pairing. The shop's breadcrumb and first section then rendered
        underneath an 83px navbar, and every .ff-sticky element pinned itself behind it.
        """
        content = self._shell()
        match = re.search(
            r"if \(position === 'sticky' \|\| position === 'fixed'\) \{(.*?)\}",
            content,
            re.S,
        )
        self.assertTrue(match, "the header-height measurement no longer tests for a pinned element")
        body = match.group(1)
        self.assertIn(
            "Math.max", body,
            "the measurement takes one candidate's height rather than the tallest pinned "
            "one — a zero-height sticky wrapper around a fixed nav publishes 0px again",
        )
        self.assertNotIn(
            "break", body,
            "the measurement stops at the first pinned element again; that is the exact "
            "regression — the wrapper is found first and measures zero",
        )

    def test_the_first_section_reserves_the_header_by_default(self):
        """Reserving must be what a section gets for doing NOTHING.

        An overlay header covers the top of the page, so a first section that reserves
        nothing renders underneath it — which is how the shop's breadcrumb and the first line
        of every product page ended up behind an 83px navbar. A hero is excused because the
        nav belongs on top of it, and the renderer marks that from the section's registered
        category, so a theme (ours or a third party's) gets the safe behaviour without
        knowing this rule exists. Inverting the default puts that burden on every theme
        author and hides content on the ones who never read this file.
        """
        shell = self._shell()

        # The reserve sits on MAIN, not on the first child. A child cannot be relied upon to
        # accept it: sections open with Bootstrap spacing utilities, which are `!important`,
        # so `py-5` beat the rule outright and held the top padding at 48px against a 75px
        # header — a blog post's breadcrumb sat behind the navbar while the bottom of the
        # same band kept its full padding. The parent takes the child's utilities out of the
        # argument instead of winning a specificity race the next utility class re-opens.
        reserve = re.search(
            r"body:has\(> header \.fixed-top\) > main\s*\{([^}]*)\}", shell
        )
        self.assertTrue(
            reserve, "the page no longer reserves an overlay header's height at all"
        )
        self.assertIn(
            "--theme-header_height", reserve.group(1),
            "the reserve no longer uses the measured header height, so it is a guess again",
        )

        # …and a hero is still excused, or it shows a band of empty page between the header
        # and its own background.
        excused = re.search(
            r"body:has\(> header \.fixed-top\) > main:has\(> \.ff-overlay-host:first-child\)\s*\{([^}]*)\}",
            shell,
        )
        self.assertTrue(
            excused,
            "the reserve is no longer excused for a hero — a hero that reserves shows a band "
            "of empty page between the header and its own background",
        )
        self.assertIn(
            "0", excused.group(1),
            "the hero exemption no longer clears the reserve",
        )

    def test_the_shell_pins_a_header_that_asks_to_stick(self):
        """`.sticky-top` on the nav is not enough, and the difference is invisible.

        A sticky element pins within its containing block; the nav's is <header>, which is
        exactly as tall as the nav, so it has no room and scrolls away. Three shipped themes
        pin <header> in their own CSS and looked fine; on the other two the "Stick to top on
        scroll" setting did nothing at all. Leaving it to themes means every future theme
        gets one chance to forget, with no symptom on the themes anyone tests.
        """
        # `[^{]*` rather than `\s*` before the brace: the rule is allowed to carry further
        # selectors in its list (it also pins `body > header.chrome-sticky`, for chrome that
        # asks to stick without the Bootstrap class). Pinning the assertion to this selector
        # being the ONLY one failed the moment a second way of asking was added — reporting
        # that the shell had stopped pinning sticky headers when it had just learned to pin
        # more of them. What is being guarded is that the rule exists and sets the position,
        # not how many selectors share it.
        match = re.search(r"body > header:has\(\.sticky-top\)[^{]*\{([^}]*)\}", self._shell())
        self.assertTrue(
            match,
            "the shell no longer pins a header whose chrome asks to stick, so the setting "
            "works only on themes that happen to pin <header> themselves",
        )
        self.assertIn("position: sticky", match.group(1))

    def test_the_boxed_gutter_insets_content_not_the_section(self):
        """A boxed page's gutter belongs to a section's CONTENT container.

        Applied to the section (or to the wrapper it renders inside), it insets the whole
        thing — so a boxed page put a 32px strip of page background down both sides of every
        full-bleed hero photo while the header's background ran to the box edge above it.
        Only one theme is boxed, so nothing else exercises this.
        """
        content = self._shell()
        match = re.search(
            r"body\[class\*=\"ff-surface-\"\] > main[^{]*\{[^}]*padding-inline[^}]*\}", content
        )
        self.assertTrue(match, "the boxed content gutter is gone — the Content Gutter setting "
                        "now does nothing on every theme")
        rule = match.group(0)
        self.assertIn(
            ".container", rule,
            "the gutter is applied to the section or its wrapper again, which insets a "
            "full-bleed background instead of the content inside it",
        )
        self.assertIn(
            "max(", rule,
            "the gutter assigns the container's padding outright — on a full-width page "
            "(gutter 0) that strips Bootstrap's own 12px and puts text against the screen "
            "edge on a phone",
        )

    def test_the_shell_floors_the_hero_clearance(self):
        """Hosting the header must cost a theme nothing.

        Without a floor in the shell, a hero clears the nav only if its theme remembered to
        say so — and a theme whose hero carries no top padding of its own (our own boxy pack)
        renders its first line behind the navbar. A theme's own rule is more specific and
        still wins.
        """
        match = re.search(
            r"body:has\(> header \.fixed-top\) > main > \.ff-overlay-host:first-child > \*\s*\{([^}]*)\}",
            self._shell(),
        )
        self.assertTrue(
            match,
            "the shell no longer floors a hosting hero's clearance, so a theme that says "
            "nothing puts its first line behind the navbar",
        )
        self.assertIn(
            "--theme-header_height", match.group(1),
            "the floor no longer uses the measured header height",
        )

    def test_a_boxed_theme_gives_a_pinned_header_the_box_edge(self):
        """A boxed theme draws the box as side rules on <header> and <main>. A header pinned
        with .fixed-top leaves the flow — its own box collapses, taking its rules with it —
        while <main>'s rules carry on running up behind it, and the nav's background covered
        one of them and not the other. The box then had an edge to the right of the header
        and none to the left.
        """
        offenders = []
        for path in sorted(glob.glob(os.path.join(_MODULES_DIR, "website_*_theme", "static", "css", "main.css"))):
            with open(path, "r", encoding="utf-8") as fh:
                css = fh.read()
            # Only a theme that boxes the page has a box edge to keep continuous.
            if "--theme-content_width: none" in css or "--theme-content_width:none" in css:
                continue
            if not re.search(r"--theme-content_width:\s*\d", css):
                continue
            if not re.search(r"header \.fixed-top\s*\{[^}]*border-(left|right|inline)", css):
                offenders.append(os.path.relpath(path, _MODULES_DIR))
        self.assertFalse(
            offenders,
            f"{len(offenders)} boxed theme(s) leave a pinned header without the box rule: "
            f"{offenders}. The box then closes on one side and not the other, which reads as "
            "a rendering fault rather than as a design.",
        )

    def test_every_theme_hero_clears_an_overlay_header(self):
        """A hero hosts the nav, so IT owns the clearance — and must take it from the
        measurement, not from a number typed in.

        Two themes hardcoded `73px` and pulled the first hero up by it unconditionally: wrong
        for every logo size, and applied even under the four header styles that occupy space
        of their own, which slid the hero under an in-flow header and clipped its first line.
        """
        offenders, hardcoded = [], []
        for path in sorted(glob.glob(os.path.join(_MODULES_DIR, "website_*_theme", "static", "css", "main.css"))):
            theme = os.path.relpath(path, _MODULES_DIR)
            with open(path, "r", encoding="utf-8") as fh:
                css = fh.read()
            rules = re.findall(r"[^}]*\.ff-overlay-host:first-child[^{]*\{[^}]*\}", css)
            if not rules:
                offenders.append(theme)
                continue
            for rule in rules:
                if "--theme-header_height" not in rule:
                    hardcoded.append(theme)
                    break
        self.assertFalse(
            offenders,
            f"{len(offenders)} theme(s) give a first hero no clearance under an overlay "
            f"header: {offenders}. The nav floats over it, so whatever the hero's own top "
            "padding is, it has to add --theme-header_height to it — otherwise its first "
            "line renders behind the navbar.",
        )
        self.assertFalse(
            hardcoded,
            f"{len(hardcoded)} theme(s) clear the header with a fixed number instead of "
            f"--theme-header_height: {hardcoded}. The height varies with the brand logo and "
            "the chosen header, so a literal is wrong on somebody's site.",
        )

    def test_only_one_place_writes_the_variable(self):
        """It was written by the transparent header's own script as well. Two writers racing
        on one variable produce a value that depends on script order."""
        writers = []
        for path in glob.glob(os.path.join(_MODULES_DIR, "website*", "templates", "*.jinja")) + [self._SHELL]:
            with open(path, "r", encoding="utf-8") as fh:
                if "setProperty('--theme-header_height'" in fh.read():
                    writers.append(os.path.relpath(path, _MODULES_DIR))
        self.assertEqual(
            len(writers), 1,
            f"{len(writers)} places write --theme-header_height ({writers}); the value then "
            f"depends on which script ran last",
        )

    def test_no_surface_hand_rolls_sticky(self):
        """Sticky is a PRIMITIVE, not something each surface writes out.

        Every sticky element on a public page sits under a header that may stay on screen, so
        every one needs the same offset — which meant every one was a separate chance to
        forget. Three did: the portal menu, the shop's order summary and its product gallery,
        in three files and two languages, each pinned to the viewport and spending every
        scroll behind the header.

        Fixing them individually would have left the next one to be found by a person. The
        shell owns `.ff-sticky`; a surface declares intent with the class and overrides only
        the gap (`--ff-sticky-gap`). This asserts nobody writes their own.

        An element that sticks inside its OWN scroll container — a table head, a frozen
        column — is genuinely not below the site header, so it is exempt. Matched as whole
        selectors: an earlier version tested the bare substring "th", which occurs in
        "the"/"this"/"with" and therefore exempted every rule in the codebase. That test
        could not fail, and passed a real regression while I watched.
        """
        # `.ff-modal-header` is the framework modal's title bar, which stays put while a tall
        # dialog's OWN body scrolls beneath it; the dialog sits above the site header.
        exempt = re.compile(r"(?:\bthead\b|\bth\s*[,{]|\.table-sticky\b|\bsticky-col\b|\.ff-modal-header\b)")
        offenders = []
        patterns = (
            os.path.join(_MODULES_DIR, "*", "static", "src", "css", "*.css"),
            os.path.join(_MODULES_DIR, "*", "static", "src", "js", "*.js"),
            os.path.join(_MODULES_DIR, "*", "templates", "*.jinja"),
        )
        shell = os.path.join("core", "templates", "web_base_template.jinja")
        for pattern in patterns:
            for path in sorted(glob.glob(pattern)):
                relative = os.path.relpath(path, _MODULES_DIR)
                if "bootstrap" in os.path.basename(path) or relative == shell:
                    continue  # vendored, or the primitive's own definition
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
                for match in re.finditer(r"position:\s*sticky", text):
                    if exempt.search(text[max(0, match.start() - 200): match.start()]):
                        continue
                    line = text.count("\n", 0, match.start()) + 1
                    offenders.append(f"{relative}:{line}")
        self.assertFalse(
            offenders,
            f"{len(offenders)} surface(s) declare `position: sticky` themselves:\n  "
            + "\n  ".join(offenders[:12])
            + "\nUse the shell's `ff-sticky` class instead — it already offsets by the site "
            "header's height, which a hand-written `top` has to remember to do. Set "
            "--ff-sticky-gap for a different gap. If the element sticks inside its own "
            "scroll container, add its selector to `exempt` with a reason.",
        )

    def test_the_primitive_offsets_by_the_header(self):
        """The primitive is only worth centralising if it does the thing correctly."""
        match = re.search(r"\.ff-sticky\s*\{[^}]*\}", self._shell())
        self.assertTrue(match, "the .ff-sticky primitive is gone")
        self.assertIn(
            "--theme-header_height", match.group(0),
            "the sticky primitive no longer clears the site header, so every surface using "
            "it is back under the header on scroll",
        )


class TestLayoutRoles(TestCase):
    """Layout roles are OPTIONAL — a theme that declares none is full-bleed, which is the
    default and what every existing site already is. But a declared `content_width` is
    written straight into `max-width`, so a value CSS cannot parse silently un-boxes the
    page rather than failing visibly."""

    def test_declared_content_width_is_a_length_or_none(self):
        for identifier, theme, css in _discover_themes():
            for mode, roles in TestThemeContract()._palettes(theme, css).items():
                width = roles.get("content_width")
                if not width:
                    continue  # not boxed — the default
                self.assertTrue(
                    _WIDTH.match(width.strip()),
                    f"{identifier} ({mode}) declares content_width={width!r}, which is not a "
                    f"CSS length or `none`. It is used as a max-width, so an unparseable "
                    f"value silently leaves the page full-bleed instead of erroring.",
                )

    def test_layout_roles_are_offered_in_the_builder(self):
        """A site owner boxes their own site; it is not only a theme-author decision. The
        roles must therefore appear in the theme's settings schema, not just its CSS."""
        import yaml as _yaml
        for identifier, _theme, _css in _discover_themes():
            path = os.path.join(_MODULES_DIR, identifier, "views", "theme.yaml")
            if not os.path.exists(path):
                continue
            with open(path, "r", encoding="utf-8") as fh:
                record = (_yaml.safe_load(fh) or [{}])[0]
            offered = {
                setting.get("id")
                for group in record.get("settings_schema") or []
                for setting in group.get("settings") or []
            }
            self.assertIn(
                "content_width", offered,
                f"{identifier} does not offer Page Width in the builder — a site owner "
                f"cannot box their own site without editing theme YAML",
            )


class TestCanvasOutranksThemeBody(TestCase):
    """The Canvas setting must actually win.

    Every shipped theme declares `body { background-color: var(--theme-background) }`, and
    theme CSS is linked AFTER the core style block. So a canvas rule written as a bare
    `body { … }` loses on source order every time and the setting silently does nothing —
    which is exactly how it shipped. It is scoped to the surface class instead, which adds
    an attribute selector and outranks a plain element selector.
    """

    def test_canvas_is_not_declared_on_a_bare_body_selector(self):
        shell = os.path.join(_MODULES_DIR, "core", "templates", "web_base_template.jinja")
        with open(shell, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn(
            'body[class*="ff-surface-"]', content,
            "the canvas rule is no longer scoped to the surface class; a bare `body` rule "
            "is overridden by every theme's own body background and the setting goes inert",
        )

    def test_chrome_that_leaves_the_flow_is_boxed_too(self):
        """A boxed page must box ALL its chrome, including the parts out of normal flow.

        The transparent header is `position: fixed`, so it is laid out against the viewport
        and a max-width on its host <header> never reaches it — on a boxed site the nav ran
        edge to edge while the content sat in the box. Any future header pinned the same way
        inherits the fix only because the rule is keyed on the positioning class rather than
        on that one template.
        """
        shell = os.path.join(_MODULES_DIR, "core", "templates", "web_base_template.jinja")
        with open(shell, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn(
            "> header .fixed-top", content,
            "the shell no longer constrains fixed-position chrome to the box — a "
            "fixed-top header escapes to the viewport edges on every boxed site",
        )

    def test_a_shipped_header_actually_uses_that_positioning(self):
        """Guards the rule above: if no header is fixed any more it is dead CSS, and this
        says so rather than leaving unexplained specificity behind."""
        headers = glob.glob(
            os.path.join(_MODULES_DIR, "website", "templates", "header_*.jinja")
        )
        self.assertTrue(headers, "no shipped headers found — the audit would pass vacuously")
        fixed = [
            os.path.basename(p)
            for p in headers
            if "fixed-top" in open(p, "r", encoding="utf-8").read()
        ]
        self.assertTrue(
            fixed,
            "no shipped header is fixed-position any more — the shell's rule constraining "
            "fixed chrome to the box may no longer be needed",
        )

    def test_every_theme_still_sets_a_body_background(self):
        """Guards the assumption above: if a theme stopped doing this the scoping would be
        unnecessary, and this test says so rather than leaving dead specificity behind."""
        found = False
        for identifier, _theme, css in _discover_themes():
            if re.search(r"\bbody\s*\{[^}]*background-color:", css):
                found = True
        self.assertTrue(
            found,
            "no shipped theme sets a body background any more — the surface-class scoping "
            "of the canvas rule may no longer be needed",
        )


class TestDarkModeOutranksModelessDefaults(TestCase):
    """A mode-specific value must beat a mode-less one, whatever load order says.

    `:root` and `[data-theme="dark"]` have IDENTICAL specificity (0,1,0), so between them the
    winner is decided by source order — and the shell's variable block is emitted after theme
    CSS. Every mode-less default therefore silently overrode the dark palette.

    The shell used to work around this with `color_keys`: a hand-maintained list of "roles
    that are mode-dependent", excluded from the :root block for dark-capable themes. It
    failed the way hand-maintained lists do — `canvas` was added as a role and never added to
    the list, so every dual-mode theme rendered dark mode with its LIGHT canvas, and the
    Canvas setting looked inert.

    Qualifying the selector fixes it once for every role, including ones not invented yet.
    These tests pin both halves: the shell must emit the qualified form, and no theme may
    declare its palette on the unqualified one.
    """

    _SHELL = os.path.join(_MODULES_DIR, "core", "templates", "web_base_template.jinja")

    def _shell(self) -> str:
        with open(self._SHELL, "r", encoding="utf-8") as fh:
            return fh.read()

    def test_the_shell_emits_dark_variables_at_higher_specificity_than_root(self):
        """Both of the shell's dark blocks — its own neutral defaults and the block it emits
        for the active theme — must be qualified. An `assertIn` of the qualified form would
        pass while one of the two was still bare, so this asserts the ABSENCE of the bare
        form instead. Descendant rules (`[data-theme="dark"] .theme-toggle`) are untouched:
        they compete with other component rules, not with :root."""
        offenders = re.findall(
            r"^\s*\[data-theme=\"dark\"\]\s*\{", self._shell(), re.MULTILINE
        )
        self.assertFalse(
            offenders,
            f"the shell declares {len(offenders)} dark variable block(s) on a bare "
            f'[data-theme="dark"] selector. That ties with :root on specificity, so which '
            f"one wins is an accident of source order. Write :root[data-theme=\"dark\"].",
        )

    def test_the_shell_keeps_no_allowlist_of_mode_dependent_roles(self):
        """The regression this design replaces: reintroducing a list means every new role
        has to be remembered, and the failure is invisible."""
        # Matches the construct, not the word: the emitter's comment names `color_keys` to
        # explain why it is gone, and that history is worth keeping readable.
        self.assertNotIn(
            "{% set color_keys", self._shell(),
            "an allowlist of mode-dependent roles is back in the shell. Specificity already "
            "orders mode over mode-less for every role; a list only re-adds the way canvas "
            "was missed.",
        )

    def test_no_theme_declares_its_dark_palette_on_an_unqualified_selector(self):
        """A theme's own CSS is in the same cascade and needs the same qualification. Only
        the palette block matters — a descendant rule like `[data-theme="dark"] .navbar`
        competes with other component rules, not with :root."""
        for identifier, theme, _css in _discover_themes():
            if not theme.get("supports_dark_mode"):
                continue
            module_dir = os.path.join(_MODULES_DIR, identifier)
            for css_rel in theme.get("css_files") or []:
                css_path = os.path.join(module_dir, "static", css_rel)
                if not os.path.exists(css_path):
                    continue
                with open(css_path, "r", encoding="utf-8") as fh:
                    text = fh.read()
                offenders = re.findall(r"^\[data-theme=\"dark\"\]\s*\{", text, re.MULTILINE)
                self.assertFalse(
                    offenders,
                    f"{identifier} declares its dark palette on a bare "
                    f'[data-theme="dark"] block. That ties with :root (0,1,0), so the '
                    f"variables injected after theme CSS override it. Write "
                    f':root[data-theme="dark"] instead.',
                )

    def test_a_dual_mode_theme_actually_overrides_the_page_ground_in_dark(self):
        """Guards the whole point: the audit above is about the dark palette WINNING, so at
        least one dual-mode theme must genuinely restate the roles that differ by mode."""
        checked = 0
        for identifier, theme, css in _discover_themes():
            if not theme.get("supports_dark_mode"):
                continue
            dark = _roles_from_css_block(css, ':root[data-theme="dark"]')
            self.assertIn(
                "background", dark,
                f"{identifier} supports dark mode but its dark block restates no page "
                f"ground — dark mode renders on the light background",
            )
            checked += 1
        self.assertTrue(checked, "no dual-mode theme found — this audit passed vacuously")


class TestDerivedVariantsTrackTheirBase(TestCase):
    """A `-hover`/`-dark`/`-light` variant must follow the role it varies.

    A theme's palette is EDITABLE — a site sets its own primary. So a variant frozen as a
    literal keeps the theme author's colour while the base becomes the customer's, and the
    two drift apart the moment anyone touches the setting. Business shipped
    `--theme-primary-dark: #4338ca` beside a correctly-derived `--theme-primary-hover`, so a
    site with an orange primary had a call-to-action that turned indigo on hover.

    `-foreground` is exempt and stays a literal: it is the text colour ON the role, which is
    a CONTRAST decision (black or white, whichever is readable), not a mix. CSS has no
    portable way to express that, so it is chosen by hand — which also means it is wrong for
    a primary light enough to need dark text, a real limitation rather than an oversight.

    Direction matters and is not asserted here: a light palette darkens on hover and a dark
    one lightens, so the mix target differs per block.
    """

    _VARIANT = re.compile(r"--theme-([a-z_]+)-(hover|dark|light|active)\s*:\s*([^;]+);")

    def test_no_variant_is_frozen_while_its_base_is_editable(self):
        frozen = []
        for identifier, _theme, css in _discover_themes():
            for base, variant, value in self._VARIANT.findall(css):
                value = value.strip()
                if "var(" in value or "color-mix" in value:
                    continue
                frozen.append(f"{identifier}: --theme-{base}-{variant}: {value}")
        self.assertFalse(
            frozen,
            f"{len(frozen)} variant(s) are frozen literals while the role they vary can be "
            f"changed by the site:\n  " + "\n  ".join(sorted(frozen)[:12])
            + "\nDerive them, e.g. color-mix(in srgb, var(--theme-primary) 85%, black) — "
            "black in a light block, white in a dark one.",
        )

    def test_the_interaction_state_follows_the_palette_everywhere_it_is_defined(self):
        """`--theme-hover` is a state, not a colour of its own — it must be derived.

        The variant rule above keys on `<role>-hover`, so the one token spelled with no role
        in front of it slipped past: every theme and the shell froze `--theme-hover` as a
        literal grey/beige. Nothing a site can set moves it — it is not in any theme's
        settings schema and no preset writes it — so choosing a palette recoloured the page
        and left every hover row, dropdown item and active nav pill on the shipped colour.
        The portal made it obvious: its whole nav rail is that one token.

        The shell's own defaults are audited too, because they are what a theme that
        declares no hover inherits — three of the four shipped themes.
        """
        frozen = []
        sources = [(identifier, css) for identifier, _theme, css in _discover_themes()]
        shell = os.path.join(_MODULES_DIR, "core", "templates", "web_base_template.jinja")
        with open(shell, "r", encoding="utf-8") as fh:
            sources.append(("web_base_template", fh.read()))

        for identifier, css in sources:
            for value in re.findall(r"--theme-hover\s*:\s*([^;]+);", css):
                value = value.strip()
                if "var(" in value or "color-mix" in value:
                    continue
                frozen.append(f"{identifier}: --theme-hover: {value}")
        self.assertFalse(
            frozen,
            f"{len(frozen)} frozen --theme-hover value(s) — a site's palette cannot move "
            f"them:\n  " + "\n  ".join(sorted(frozen))
            + "\nDerive it from a role the site DOES set, e.g. "
            "color-mix(in srgb, var(--theme-text) 8%, var(--theme-surface)).",
        )

    def test_a_scale_definition_is_a_literal_not_a_reference_to_itself(self):
        """The failure the literal-budget gate caused when it could not tell a token's
        DEFINITION from a usage: pressed to replace every literal, the definitions became
        `--theme-transition: var(--theme-transition)`. A circular custom property is invalid,
        so every rule using it silently lost its transition — in all four themes at once."""
        circular = []
        for identifier, _theme, css in _discover_themes():
            for name, value in re.findall(r"--theme-([a-z0-9_-]+)\s*:\s*([^;]+);", css):
                if f"var(--theme-{name})" in value:
                    circular.append(f"{identifier}: --theme-{name}")
        self.assertFalse(
            circular,
            f"{len(circular)} custom propert(y/ies) refer to themselves, which makes them "
            f"invalid and drops every rule that uses them:\n  " + "\n  ".join(circular[:10]),
        )
