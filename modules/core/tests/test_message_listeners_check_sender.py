# SPDX-License-Identifier: Apache-2.0
"""Every `message` listener checks who sent the message before acting on it.

`postMessage` can be sent by ANY window holding a reference to ours — and any site can get one:
`w = window.open("https://customer.example/")` hands the opener a handle to the page and to every
frame inside it. The builder-preview script on every website/portal page acted on messages with
no check of their sender: `section-add` wrote the message's `html` into the page with innerHTML
(`<img src=x onerror=…>` runs), and `preview-browse` navigated to the message's `path`
(`javascript:` included). So any site a signed-in member of staff visited could run script on
the customer's own origin — the origin of the back office and its API — with that person's
session. The Report Studio and campaign editor frames (same-origin `srcdoc`) had the same gap.

Nothing in the browser reports an unchecked listener, so the rule is pinned here: a listener
compares `event.source` with the one window it expects (and, where it can, `event.origin`).
"""

import pathlib
import re

from fullfinity.engine.testing import TestCase

_LISTENER = re.compile(r"""addEventListener\(\s*['"]message['"]\s*,\s*(function\s*\(\s*(\w+)\s*\)|(\w+))""")


def _handler_body(text: str, match) -> str:
    """The source of the handler a listener registers: inline, or a named function nearby."""
    if match.group(1).startswith("function"):
        return text[match.end(): match.end() + 600]
    name = match.group(3)
    for definition in (
        rf"function\s+{name}\s*\(", rf"const\s+{name}\s*=\s*(?:useCallback\()?\s*(?:async\s*)?\(?",
        rf"let\s+{name}\s*=", rf"var\s+{name}\s*=",
    ):
        found = list(re.finditer(definition, text))
        if found:
            # The definition closest BEFORE the listener (or the first one, if all follow it).
            before = [f for f in found if f.start() < match.start()]
            chosen = before[-1] if before else found[0]
            return text[chosen.end(): chosen.end() + 600]
    return ""


class TestMessageListenersCheckSender(TestCase):
    def test_every_message_listener_checks_its_sender(self):
        repo = pathlib.Path(__file__).resolve().parents[4]
        roots = [repo / "fullfinity", repo / "app" / "src"]
        offenders = []
        for root in roots:
            for path in root.rglob("*"):
                if path.suffix not in (".js", ".jsx", ".jinja", ".html", ".py") or not path.is_file():
                    continue
                if "tests" in path.parts or ".test." in path.name or "node_modules" in path.parts:
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
                for match in _LISTENER.finditer(text):
                    if not re.search(r"\.source\s*[!=]==", _handler_body(text, match)):
                        line = text[: match.start()].count("\n") + 1
                        offenders.append(f"{path.relative_to(repo)}:{line}")
        self.assertEqual(
            offenders, [],
            "a `message` handler must first check `event.source` (and `event.origin` where it can) "
            "against the window it expects; any site can postMessage to a page it opened",
        )
