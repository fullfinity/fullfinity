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
from fullfinity.modules.core.tag_palette import TAG_PALETTE, TAG_SWATCHES, swatch_for

_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")


class TagPaletteTest(TestCase):
    async def test_every_swatch_is_a_six_digit_hex_with_a_text_colour(self):
        self.assertEqual(len(TAG_PALETTE), 12)
        self.assertEqual(len(set(TAG_SWATCHES)), 12)
        for swatch in TAG_PALETTE:
            self.assertTrue(_HEX.match(swatch["hex"]), swatch)
            self.assertTrue(_HEX.match(swatch["text"]), swatch)

    async def test_rotation_wraps(self):
        self.assertEqual(swatch_for(0), TAG_SWATCHES[0])
        self.assertEqual(swatch_for(12), TAG_SWATCHES[0])
        self.assertEqual(swatch_for(13), TAG_SWATCHES[1])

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
