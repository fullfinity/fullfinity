# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for the blog (prefixed `_` to stay out of model discovery)."""

import re


def slugify(text):
    """The URL slug a name starts with: lowercase letters, digits and single hyphens.

    The one rule for every blog record that has an address — a post, a category, a tag.
    """
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
