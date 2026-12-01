# SPDX-License-Identifier: Apache-2.0
"""The links in a section's settings, checked before any template sees them.

Website templates are autoescaped, so a setting printed into a page is always text — except in
one place escaping cannot help: a link. `href="{{ settings.button_link }}"` with the value
`javascript:…` contains no character an escaper changes, and runs when the visitor clicks.

So every setting a schema declares as a link (`type: url`) or a picture (`type: image`) — at the
top level and inside repeater rows — is checked here, and one whose scheme would run or load
something is emptied. Done on the SETTINGS rather than in each template, because there are
hundreds of templates (and theme and app-store ones we never see) and one function every render
path calls. A field that carries a link but is declared `type: text` is caught by
`test_section_settings_escaped`, which renders every section with a hostile value in every field.
"""

from fullfinity.engine.html_sanitize import is_safe_url

#: Schema field type → the tag whose rules its value follows (`data:image/` only in an image).
_LINK_TYPES = {"url": "a", "image": "img"}


def _fields(entry: dict):
    return entry.get("fields") or entry.get("schema") or []


def _clean(schema, settings: dict) -> dict:
    out = dict(settings)
    for entry in schema or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        key, kind = entry["id"], entry.get("type")
        if key not in out:
            continue
        value = out[key]
        if kind in _LINK_TYPES:
            if isinstance(value, str) and not is_safe_url(value, _LINK_TYPES[kind]):
                out[key] = ""
        elif kind == "repeater" and isinstance(value, list):
            rows = _fields(entry)
            out[key] = [_clean(rows, row) if isinstance(row, dict) else row for row in value]
    return out


def safe_link_settings(schema, settings) -> dict:
    """`settings` with every declared link or image field that would run script emptied.

    Returns a new dict; the input (often a template's shared `default_settings`) is untouched.
    """
    if not settings:
        return {}
    return _clean(schema, settings)
