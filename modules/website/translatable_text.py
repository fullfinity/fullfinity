# SPDX-License-Identifier: Apache-2.0
"""Which strings in a blob of site content are prose a translator should see."""


def collect_text_values(target: dict, obj):
    """Add every translatable string found in `obj` to `target`, keyed by itself.

    Walks strings, dicts and lists, so a section's whole `settings_data` blob can be handed
    over without knowing its shape. Skips anything that is plainly not prose — URLs, colours,
    CSS values, and fragments with no letters in them — because a translator asked to render
    "#f5f5f5" in French will happily invent something.

    A helper, not a model method: the content modules that extend
    `Website._collect_translatable_strings` call it to apply the same judgement rather than
    each writing their own filter — there is nothing in it for a module to change.
    """
    if isinstance(obj, str):
        text = obj.strip()
        if len(text) >= 2 and any(c.isalpha() for c in text):
            if not text.startswith(("http", "#", ".", "rgb", "var(", "/")):
                target[text] = text
    elif isinstance(obj, dict):
        for value in obj.values():
            collect_text_values(target, value)
    elif isinstance(obj, list):
        for item in obj:
            collect_text_values(target, item)
