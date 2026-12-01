# SPDX-License-Identifier: Apache-2.0
"""A shipped SEO title is one phrase: the site name is its only suffix.

A website renders every page except the home page as "Title | Site name". A title we ship that
carries its own separator ("Deploy — your own server, run by us", "Office Furniture | Desks,
Chairs & More") is titled twice: "Deploy — your own server, run by us | Fullfinity". Nothing
errors and the page looks fine, only its tab and search result read wrong. It shipped on eight
fullfinity.com pages and in the website, shop and blog demo data, which is the example every new
site copies.

A customer may still type a separator into their own title; this pins only the data we ship.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_shipped_titles_have_no_separator
"""
import re
from pathlib import Path

import yaml

from fullfinity.engine.testing import TestCase

_REPO = Path(__file__).resolve().parents[4]
_ROOTS = [_REPO / "fullfinity" / "modules", _REPO / "fullfinity" / "enterprise", _REPO / "custom"]
_DATA_DIRS = {"data", "demo", "templates"}
_TITLE_KEYS = {"meta_title", "website_meta_title"}
_SEPARATOR = re.compile(r"\s[|—–\-·]\s")


def _titles(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _TITLE_KEYS and isinstance(value, str):
                yield value
            else:
                yield from _titles(value)
    elif isinstance(node, list):
        for item in node:
            yield from _titles(item)


class TestShippedTitlesHaveNoSeparator(TestCase):
    async def test_no_shipped_seo_title_carries_its_own_separator(self):
        offenders = []
        for root in _ROOTS:
            if not root.is_dir():
                continue
            for path in root.rglob("*.yaml"):
                if not _DATA_DIRS.intersection(path.relative_to(root).parts[1:-1]):
                    continue
                text = path.read_text(encoding="utf-8")
                if "meta_title" not in text:
                    continue
                for title in _titles(yaml.safe_load(text)):
                    if _SEPARATOR.search(title):
                        offenders.append(f"{path.relative_to(_REPO)}: {title!r}")
        self.assertEqual(offenders, [], "The site adds ' | Site name' after a page's title, so a "
                         "shipped title must be one phrase with no separator of its own:\n"
                         + "\n".join(offenders))
