# SPDX-License-Identifier: Apache-2.0
"""Guard: an icon-only link or button on a server-rendered page has an accessible name.

A ``<a>``/``<button>`` whose only content is a glyph — a Bootstrap ``<i class="bi …">``, an
inline ``<svg>``, ``{{ lucide(…) }}`` — is announced by a screen reader as "link" or
"button" and nothing else (WCAG 2.2 SC 2.4.4 / 4.1.2). It renders, it works with a mouse,
and nothing anywhere errors, so it is gated here instead of written down: the website
footer's social links, a theme's carousel arrows and the portal's clear-search X all shipped
that way.

Accepted: ``aria-label``, ``aria-labelledby`` or ``title`` on the element, or any visible
text (including a ``{{ … }}`` / ``${…}`` expression) beside the icon. Name it through the
translator — ``aria-label="{{ t('Search') }}"`` — except a brand's own name ("LinkedIn").

Scans statically (no DB): every module's Jinja templates and island JS, installed or not.
"""

import glob
import os
import re

import fullfinity
from fullfinity.engine.testing import TestCase

PACKAGE_ROOT = os.path.dirname(os.path.abspath(fullfinity.__file__))

_OPEN = re.compile(r"<(a|button)(\s[^<>]*?)?>", re.S)
_ICON = re.compile(r"<i\b[^>]*>\s*</i>|\{\{\s*lucide\([^}]*\)\s*\}\}|<svg\b.*?</svg>", re.S)
_NAMED = re.compile(r"aria-label|aria-labelledby|\stitle=")


def nameless_icon_controls(path, source):
    """``path:line`` of every icon-only <a>/<button> in ``source`` without a name."""
    found = []
    for match in _OPEN.finditer(source):
        tag, attrs = match.group(1), match.group(2) or ""
        if _NAMED.search(attrs):
            continue
        end = source.find(f"</{tag}>", match.end())
        if end == -1 or end - match.end() > 1500:
            continue
        inner = source[match.end():end]
        if not _ICON.search(inner):
            continue
        rest = _ICON.sub("", inner)
        rest = re.sub(r"\{#.*?#\}|\{%.*?%\}", "", rest, flags=re.S)
        if re.search(r"\{\{|\$\{", rest):
            continue  # text supplied at render time
        if re.sub(r"<[^>]+>", "", rest).strip():
            continue
        found.append(f"{os.path.relpath(path, PACKAGE_ROOT)}:{source.count(chr(10), 0, match.start()) + 1}")
    return found


class IconOnlyControlsNamedTest(TestCase):
    async def test_every_icon_only_link_and_button_is_named(self):
        files = glob.glob(os.path.join(PACKAGE_ROOT, "**", "templates", "**", "*.jinja"), recursive=True)
        files += glob.glob(os.path.join(PACKAGE_ROOT, "**", "static", "src", "js", "**", "*.js"), recursive=True)
        offenders = []
        for path in files:
            with open(path, encoding="utf-8") as fh:
                offenders += nameless_icon_controls(path, fh.read())
        self.assertEqual(
            offenders, [],
            "Icon-only links/buttons with no accessible name — add aria-label=\"{{ t('…') }}\":\n"
            + "\n".join(offenders),
        )

    async def test_detector_flags_an_unnamed_icon_link(self):
        self.assertEqual(len(nameless_icon_controls("x", '<a href="#"><i class="bi bi-x"></i></a>')), 1)
        self.assertEqual(nameless_icon_controls("x", '<a href="#" aria-label="X"><i class="bi bi-x"></i></a>'), [])
        self.assertEqual(nameless_icon_controls("x", '<a href="#"><i class="bi bi-x"></i> {{ t("Close") }}</a>'), [])
        self.assertEqual(len(nameless_icon_controls("x", "<button>{{ lucide('Search') }}</button>")), 1)
