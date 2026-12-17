# SPDX-License-Identifier: Apache-2.0
"""The tag palette is defined once, in Python, and generated into the browser's shared
vocabulary. Two hand-maintained copies would drift with nothing raised — the server would
hand a new label a swatch the picker cannot show as selected. This pins that the generated
copy is current (run `fullfinity-server --rebuild` when it is not) and that the palette is
well-formed.
"""

import json
import os
import re

from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.tag_palette import (
    TAG_AUTO_SWATCHES,
    TAG_NEUTRAL_SWATCH,
    TAG_PALETTE,
    TAG_SWATCHES,
    auto_swatch,
    tag_color,
)

_CASES = os.path.join(os.path.dirname(__file__), "tag_auto_color_cases.json")

_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")


class TagPaletteTest(TestCase):
    async def test_every_swatch_is_a_six_digit_hex_with_a_text_colour(self):
        self.assertEqual(len(TAG_PALETTE), 12)
        self.assertEqual(len(set(TAG_SWATCHES)), 12)
        for swatch in TAG_PALETTE:
            self.assertTrue(_HEX.match(swatch["hex"]), swatch)
            self.assertTrue(_HEX.match(swatch["text"]), swatch)

    async def test_the_automatic_swatches_leave_out_only_the_neutral_grey(self):
        """Grey on a tag reads as "not coloured", so it is never handed out automatically —
        every other swatch is, and grey stays a choice in the picker."""
        self.assertNotIn(TAG_NEUTRAL_SWATCH, TAG_AUTO_SWATCHES)
        self.assertEqual(set(TAG_AUTO_SWATCHES) | {TAG_NEUTRAL_SWATCH}, set(TAG_SWATCHES))

    async def test_rotation_wraps(self):
        size = len(TAG_AUTO_SWATCHES)
        self.assertEqual(auto_swatch(0), TAG_AUTO_SWATCHES[0])
        self.assertEqual(auto_swatch(size), TAG_AUTO_SWATCHES[0])
        self.assertEqual(auto_swatch(size + 1), TAG_AUTO_SWATCHES[1])

    async def test_the_drawn_colour_matches_the_shared_cases(self):
        """The browser's `tagColors` reads the same file, so a tag nobody coloured is drawn in
        the same swatch in the app and on the website."""
        with open(_CASES, encoding="utf-8") as handle:
            cases = json.load(handle)["cases"]
        for case in cases:
            self.assertEqual(tag_color(case["color"], case["id"]), case["expected"], case)

    async def test_the_generated_browser_copy_is_current(self):
        repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
        path = os.path.join(repo, "app", "src", "utils", "sharedVocabulary.generated.js")
        if not os.path.exists(path):
            self.skipTest("frontend source is not present in this checkout")
        with open(path, encoding="utf-8") as handle:
            source = handle.read()
        match = re.search(r"export const TAG_PALETTE = (\[.*?\]);", source, re.S)
        self.assertIsNotNone(match, "sharedVocabulary.generated.js carries no TAG_PALETTE — rebuild")
        self.assertEqual(
            json.loads(match.group(1)), TAG_PALETTE,
            "the browser's tag palette is stale — run `fullfinity-server --rebuild --init-only`",
        )
        match = re.search(r"export const TAG_AUTO_SWATCHES = (\[.*?\]);", source, re.S)
        self.assertIsNotNone(match, "sharedVocabulary.generated.js carries no TAG_AUTO_SWATCHES — rebuild")
        self.assertEqual(
            json.loads(match.group(1)), TAG_AUTO_SWATCHES,
            "the browser's automatic swatches are stale — run `fullfinity-server --rebuild --init-only`",
        )
