# SPDX-License-Identifier: Apache-2.0
"""Guard: the Bootstrap→theme bridge is current, and every solid primary fill carries its text.

Bootstrap hardcodes white text on its primary fills because its primary is dark blue. The
bridge remaps those fills onto the theme's primary, which is near-white in a dark mode — so
a fill remapped without its foreground renders white on white. A hovered `.btn-primary`
did exactly that: `.btn:hover` outranks a theme's `.btn-primary`, so the hover read
Bootstrap's `--bs-btn-hover-color: #fff` over the theme's near-white hover background.

Nothing raises when it happens; the button's label simply vanishes. The generator now
pairs each solid `--bs-*-bg` with its sibling `--bs-*-color`; this pins that the committed
sheet is that generator's output and that the pairing is present.
"""

import importlib.util
import pathlib
import re

from fullfinity.engine.testing import TestCase

REPO = pathlib.Path(__file__).resolve().parents[4]
SCRIPT = REPO / "scripts/generate_theme_bridge.py"


def _generator():
    spec = importlib.util.spec_from_file_location("generate_theme_bridge", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestThemeBridgeForegrounds(TestCase):
    async def test_committed_bridge_is_generated_output(self):
        gen = _generator()
        self.assertEqual(
            gen.OUTPUT.read_text(), gen.generate(),
            "bootstrap-theme-bridge.css is stale — rerun scripts/generate_theme_bridge.py",
        )

    async def test_every_solid_primary_fill_has_a_foreground(self):
        gen = _generator()
        css = gen.generate()
        missing = []
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            props = dict(re.findall(r"(--bs-[\w-]+):\s*([^;]+);", body))
            for name, value in props.items():
                if not name.endswith("-bg") or "color-mix" in value:
                    continue
                sibling = name[: -len("-bg")] + "-color"
                bootstrap_has_sibling = re.search(
                    re.escape(selector.strip()) + r"\{[^}]*" + re.escape(sibling) + ":",
                    gen.BOOTSTRAP.read_text(),
                )
                if bootstrap_has_sibling and sibling not in props:
                    missing.append(f"{selector.strip()} {sibling}")
        self.assertEqual(missing, [], "solid primary fills remapped without their foreground")
        self.assertIn("--bs-btn-hover-color: var(--theme-primary-foreground", css)
