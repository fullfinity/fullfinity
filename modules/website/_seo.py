# SPDX-License-Identifier: Apache-2.0
"""The one answer to "what is this page's title when it sets none of its own?"

Asked by the page render (through the web controller's `_page_title`, for builder pages and the
pages an app's route draws alike) and by the settings panels that show the automatic title as a
placeholder, so an empty box reads as "automatic" — so it lives here and all of them call it.
Copies drift, and none of them says so: route-drawn pages once titled themselves with their bare
name while builder pages ended in the site name, and the routes that wanted a suffix each wrote
their own ("Cart | Site", "Article — Help Center", "Category - Blog").
"""

import re

SEPARATOR = " | "
# What a hand-written title has put between itself and the site name: "Pricing — Acme",
# "Pricing - Acme", "Pricing: Acme", "Pricing · Acme", "Pricing | Acme".
_TRAILING_SEPARATORS = "|—–-·:"


def _without_site_suffix(title, website_name):
    """``title`` with a trailing site name (behind any separator) taken off, so a typed title
    that already carries the brand is normalised to ours instead of being branded twice."""
    if not website_name:
        return title
    if title.casefold() == website_name.casefold():
        return ""
    pattern = rf"\s*[{re.escape(_TRAILING_SEPARATORS)}]\s*{re.escape(website_name)}\s*$"
    return re.sub(pattern, "", title, flags=re.IGNORECASE).strip()


def automatic_page_title(page_name, website_name, *, is_home, site_default_title=None, section=None,
                         typed_title=None):
    """The title a page carries in browser tabs, search results and social cards.

    - The home page is the site: its own typed title, else the website's default title, else
      the site's name.
    - Any other page ENDS in the site name, always: "Page name | Site name", or
      "Page name | Section | Site name" when it sits inside an app's section (an article in the
      Help Center, a lesson in its course). A title someone typed (``typed_title``) replaces the
      page name and section, not the site name — and one that already ends in the site name, by
      whatever separator, is normalised rather than branded twice.

    Typed titles were once used exactly as written, so a site's tabs ended in its name only where
    the writer remembered to add it, each with its own separator ("— Site", "| Site", none). And
    every untitled page once took the website's default title whole — one title for every page —
    which on a new install was "Fullfinity - Modern Business Software", titling the customer's
    site after us.
    """
    if is_home:
        return typed_title or site_default_title or website_name or page_name or ""
    if typed_title:
        parts = [_without_site_suffix(typed_title.strip(), website_name), website_name]
    else:
        parts = [page_name, section if section != page_name else None, website_name]
    return SEPARATOR.join(p for p in parts if p)
