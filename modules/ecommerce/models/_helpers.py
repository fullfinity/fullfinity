# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for the shop (prefixed `_` to stay out of model discovery)."""

import re


def slugify(text):
    """The URL slug a name starts with — the one rule for products and shop categories."""
    slug = (text or "").lower().strip()
    slug = re.sub(r"[^\w\s-]", "", slug)
    slug = re.sub(r"[\s_]+", "-", slug)
    slug = re.sub(r"-+", "-", slug)
    return slug.strip("-")
