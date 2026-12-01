# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for elearning (prefixed `_` to stay out of model discovery)."""

import re


def slugify(text):
    """The URL slug a name starts with: lowercase letters, digits and single hyphens.

    The one rule for a course, its lessons and the catalog's categories.
    """
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def video_embed_url(url: str, provider: str = "YouTube") -> str:
    """Convert a YouTube/Vimeo watch or share URL into an embeddable player URL.

    Tolerant of the common URL shapes learners paste. Returns "" for an empty URL.
    """
    url = (url or "").strip()
    if not url:
        return ""
    if provider == "Vimeo":
        vid = url.split("?")[0].rstrip("/").split("/")[-1]
        return f"https://player.vimeo.com/video/{vid}"
    # YouTube
    m = re.search(r"[?&]v=([^&]+)", url)
    if m:
        vid = m.group(1)
    elif "youtu.be/" in url:
        vid = url.split("youtu.be/")[1].split("?")[0]
    elif "embed/" in url:
        vid = url.split("embed/")[1].split("?")[0]
    else:
        vid = url
    return f"https://www.youtube.com/embed/{vid}"
