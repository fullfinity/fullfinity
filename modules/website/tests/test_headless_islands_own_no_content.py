# SPDX-License-Identifier: Apache-2.0
"""No template puts real content inside an island that renders nothing.

Mounting an island starts with `el.innerHTML = ''` — server-rendered children are treated as
a loading fallback and cleared. For an island that RENDERS something, that is the intended
swap. For a *headless* one — a component that attaches scroll or resize behaviour and returns
`null` — nothing replaces what was cleared, so every child silently disappears.

That is what happened to the Parallax and Carousel sections across four packs: their heading,
copy, buttons, background and slides were all nested inside the behaviour island, so adding
one produced an empty band. Neither component ever needed to own that markup — both find
their targets with `getElementById`.

The headless list is read from the components themselves rather than hardcoded, so a new
behaviour island is covered the day it is written.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k HeadlessIslands
"""

import glob
import os
import re

from fullfinity.engine.testing import TestCase

_MODULES = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))


def _headless_components():
    """Names of islands that render nothing — mounting one empties its element."""
    headless = set()
    for path in glob.glob(os.path.join(_MODULES, "*", "static", "src", "js", "*.js")):
        with open(path, "r", encoding="utf-8") as fh:
            source = fh.read()
        starts = [(m.group(1), m.end()) for m in
                  re.finditer(r'registry\.component\(\s*"(\w+)"', source)]
        for index, (name, start) in enumerate(starts):
            end = starts[index + 1][1] if index + 1 < len(starts) else len(source)
            if re.search(r"return null;\s*\}\s*\);", source[start:end]):
                headless.add(name)
    return headless


def _island_children(markup: str, component: str) -> str:
    """Whatever a template nests inside that component's element ("" if none)."""
    opening = re.search(r'<div\b[^>]*data-component="%s"[^>]*>' % re.escape(component),
                        markup, re.DOTALL)
    if not opening:
        return ""
    depth, cursor = 1, opening.end()
    for token in re.finditer(r"<div\b|</div>", markup[opening.end():]):
        depth += 1 if token.group(0) == "<div" else -1
        if depth == 0:
            return markup[cursor:opening.end() + token.start()]
    return ""


class TestHeadlessIslands(TestCase):
    def test_a_behaviour_island_wraps_nothing(self):
        headless = _headless_components()
        self.assertTrue(headless, "no headless islands found — the scan would be vacuous")

        offenders = []
        for path in sorted(glob.glob(os.path.join(_MODULES, "*", "templates", "*.jinja"))):
            with open(path, "r", encoding="utf-8") as fh:
                markup = fh.read()
            for component in sorted(headless):
                inner = _island_children(markup, component)
                # Comments are not content — a note about why the mount point is empty is fine.
                if re.sub(r"\{#.*?#\}", "", inner, flags=re.DOTALL).strip():
                    offenders.append(f"{os.path.relpath(path, _MODULES)} → {component}")

        self.assertEqual(
            [], offenders,
            "content nested inside an island that renders nothing — it is cleared on mount "
            "and never redrawn. Make the island an empty sibling:\n  " + "\n  ".join(offenders),
        )
