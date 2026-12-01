# SPDX-License-Identifier: Apache-2.0
"""Opening a post in the editor and saving it changes nothing a reader would see.

The editor stores the forum's plain-text markup (it is a way of typing a post, not a source
of HTML), so every edit is a round trip: stored text → the server's HTML → the editor →
stored text. If the editor's serializer drifts from the server's formatter, posts quietly
change shape every time someone edits them. This runs the COMMITTED bundle under jsdom.

Run: ./fullfinity-server -c config.yaml test --module forum -k test_editor_round_trip
"""

import json
import os
import shutil
import subprocess

from fullfinity.engine.testing import TestCase
from fullfinity.modules.forum.models._format import render_post_html

HERE = os.path.dirname(os.path.abspath(__file__))
FORUM = os.path.dirname(HERE)
REPO = os.path.abspath(os.path.join(FORUM, "..", "..", ".."))
BUNDLE = os.path.join(FORUM, "static", "src", "js", "vendor", "editor.bundle.js")
APP = os.path.join(REPO, "app")

SAMPLES = [
    "**Bold** and *italic* and `code`",
    "Line one\nline two\n\nNew paragraph",
    "See https://example.com/guide and [the docs](https://example.com/docs).",
    "> quoted text\n> more\n\nafter",
    "- one\n- **two**\n- three",
    "```\nDate,Amount\n2025-03-01,-120.50\n```",
    "Escaped <b>tags</b> stay text & so do ampersands",
]


class TestEditorRoundTrip(TestCase):
    async def test_editing_a_post_preserves_it(self):
        node = shutil.which("node")
        if not node or not os.path.isdir(os.path.join(APP, "node_modules", "jsdom")):
            self.skipTest("node and the app's jsdom are needed to run the editor bundle")
        self.assertTrue(os.path.isfile(BUNDLE), "the editor bundle is not built — run `npm run build` in forum/static")
        html = [render_post_html(s) for s in SAMPLES]
        result = subprocess.run(
            [node, os.path.join(HERE, "editor_round_trip.mjs"), BUNDLE, APP, json.dumps(html)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        back = json.loads(result.stdout)
        for original, edited in zip(SAMPLES, back):
            self.assertEqual(render_post_html(edited), render_post_html(original), f"{original!r} came back as {edited!r}")
