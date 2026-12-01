# SPDX-License-Identifier: Apache-2.0
"""One resolution of the company's brand colour, for every surface that paints with it.

The setting is `Configuration.brand_color` (company-scoped, declared default `#1a1a1a`).
It used to be read three different ways with three different stand-ins for "unset" — the
email wrapper hardcoded a slate `#2c3e50` and never read the setting at all, the portal
button fell back to that same slate, and PDF reports fell back to a blue `#0d6efd`. So a
company that had never touched the setting saw the form say `#1a1a1a` and got a blue
report under a slate email header, and one that *had* set a colour still got the slate.

`get_config` already resolves an unstored setting to the field's declared default, which
is exactly the value the settings form displays — so there is no fallback constant here
and none belongs anywhere else.
"""

from fullfinity.engine.base import get_model

# Legible foregrounds to place on top of the brand colour. Near-black rather than pure
# black so a light brand keeps the same ink as the rest of the email body.
_ON_BRAND_LIGHT = "#ffffff"
_ON_BRAND_DARK = "#1a1a1a"


async def resolve_brand_color(company_id: int | None) -> str:
    """The company's brand colour, or the declared default when it was never set."""
    return await get_model("Configuration").get_config("brand_color", company_id)


def on_brand_text(brand_color: str) -> str:
    """The text/logo colour to place ON the brand colour.

    White is only legible on a dark brand. A company that picks a pale brand colour would
    otherwise get an invisible header, so pick whichever of the two inks contrasts more.
    """
    luminance = _relative_luminance(brand_color)
    if luminance is None:
        return _ON_BRAND_LIGHT
    return _ON_BRAND_DARK if luminance > 0.45 else _ON_BRAND_LIGHT


def _relative_luminance(hex_color: str) -> float | None:
    """WCAG relative luminance of a `#rgb`/`#rrggbb` colour, or None if unparseable."""
    if not hex_color:
        return None
    value = hex_color.strip().lstrip("#")
    if len(value) == 3:
        value = "".join(c * 2 for c in value)
    if len(value) != 6:
        return None
    try:
        channels = [int(value[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    except ValueError:
        return None
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]
