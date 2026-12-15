# SPDX-License-Identifier: Apache-2.0
"""The pieces a page title is built from. The title itself is `Website.page_title`.

It was once a function here, which the page render and the SEO panels each called. A function
cannot be overridden, so a module that wanted another title pattern could only override the
render, and the panels went on showing the old one as the "automatic" title. A model method is
one answer that a module can still replace.
"""

import re

SEPARATOR = " | "
# What a hand-written title has put between itself and the site name: "Pricing — Acme",
# "Pricing - Acme", "Pricing: Acme", "Pricing · Acme", "Pricing | Acme".
_TRAILING_SEPARATORS = "|—–-·:"


def without_site_suffix(title, website_name):
    """``title`` with a trailing site name (behind any separator) taken off, so a typed title
    that already carries the brand is normalised to ours instead of being branded twice."""
    if not website_name:
        return title
    if title.casefold() == website_name.casefold():
        return ""
    pattern = rf"\s*[{re.escape(_TRAILING_SEPARATORS)}]\s*{re.escape(website_name)}\s*$"
    return re.sub(pattern, "", title, flags=re.IGNORECASE).strip()
