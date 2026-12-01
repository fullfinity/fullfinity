# SPDX-License-Identifier: Apache-2.0
"""Guard: every server-rendered page raises toasts through the shared framework channel.

Portal, website, ecommerce, theme and kiosk pages all get their interactivity from the
Preact islands framework (`core/static/src/js/framework.js`), which exposes
`window.fullfinity.toast`. That channel owns the entire visual vocabulary of a toast —
five intents, one card, a coloured accent, and a card that reads from the active website
theme so it is correct on a dark theme.

Hand-rolling a second one is not hypothetical, and the cost is not theoretical: the
website side ran a complete parallel implementation for a long time, with its own
hardcoded hex palette and no dark-mode handling at all, purely because nothing said no.
Nobody catches that in review — it looks fine in the one theme the author had open.

The React admin app has the same contract, pinned on its own side by
`app/src/utils/notify.guardrail.test.js`.
"""

import glob
import os
import re

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))

# A container or element that names itself a toast: the shape a parallel implementation
# always takes, whether it's authored in JS, in a template, or in inline CSS in a route.
HANDROLLED = re.compile(r"""(class|className|id)\s*=\s*["'`][^"'`]*\btoast\b""", re.I)
TOAST_CSS = re.compile(r"""(^|[\s,{}])[.#][\w-]*toast[\w-]*\s*[{,]""", re.I | re.M)

# `framework.js` IS the channel. The attendance terminal is a wall-mounted kiosk read from
# a few feet away, where the shared 360px card is genuinely unreadable — it carries the
# same idea at kiosk scale and says so in a comment beside its CSS.
ALLOWED = {
    os.path.join("fullfinity", "modules", "core", "static", "src", "js", "framework.js"),
    os.path.join("fullfinity", "modules", "hr_attendance", "routes", "terminal.py"),
    os.path.join("fullfinity", "modules", "hr_attendance", "static", "src", "js", "components.js"),
}

ADVICE = (
    "Raise toasts through window.fullfinity.toast — toast.success / .error / .warning / "
    ".info / .neutral, or toast.show({type, title, message}). A second implementation is "
    "how the product ends up with two toast designs that drift apart on theming and dark "
    "mode. Offending sites:\n  "
)


def _source_files():
    """Every authored (non-vendored) front-end-bearing file under modules + enterprise."""
    patterns = ("*.js", "*.jinja", "*.html", "*.py", "*.css")
    for root in ("fullfinity/modules", "fullfinity/enterprise"):
        for pattern in patterns:
            for path in glob.glob(os.path.join(REPO_ROOT, root, "**", pattern), recursive=True):
                rel = os.path.relpath(path, REPO_ROOT)
                # Vendored libraries and build output are not ours to police — only the
                # code we author. Bootstrap ships its own `.toast` component, and we are
                # not going to fork Bootstrap over it.
                parts = rel.split(os.sep)
                if "node_modules" in parts or "dist" in parts or "vendor" in parts:
                    continue
                if os.path.basename(rel).startswith("bootstrap") or ".min." in rel:
                    continue
                if rel in ALLOWED:
                    continue
                yield rel, path


class ToastSingleChannelTest(TestCase):
    async def test_scan_actually_reads_the_tree(self):
        """A scan that silently walks nothing passes forever."""
        self.assertGreater(len(list(_source_files())), 500)

    async def test_no_handrolled_toast_elements(self):
        offenders = []
        for rel, path in _source_files():
            try:
                lines = open(path, encoding="utf-8").read().split("\n")
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(lines, start=1):
                if HANDROLLED.search(line) or TOAST_CSS.search(line):
                    offenders.append(f"{rel}:{number}")

        self.assertEqual(offenders, [], ADVICE + "\n  ".join(offenders))
