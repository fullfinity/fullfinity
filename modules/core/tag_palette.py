# SPDX-License-Identifier: Apache-2.0
"""The tag palette — the ONE set of swatches a tag, label or category may be coloured with.

A tag colour is a choice from this list, never a free value: a board's labels, a lead's
tags and a ticket's tags all draw from the same twelve pastels, so a whole list of them
reads as one system, and every swatch ships a text colour that was CHOSEN against it (a
luminance rule gets white-on-yellow right; it does not get "dark red on pastel red").

The value stored on a record is the swatch's hex — the shape every colour field stores, so
`ColorInput` edits tags (`swatches: true`) and free colours alike. This list is the SOURCE:
`fullfinity-server --rebuild` writes it into the browser's shared vocabulary
(`app/src/utils/sharedVocabulary.generated.js`), which `tagPalette.js` reads, and
`core/tests/test_tag_palette.py` fails when the generated copy is stale.

A tag nobody coloured is drawn in an AUTOMATIC swatch picked by its id (`auto_swatch`), so a
fresh database's tags come out distinct instead of one grey. The automatic swatches leave out
the neutral grey, which reads as "not coloured" — grey stays a deliberate choice in the
picker. The browser (`tagColors`) and the server (the events page, `BoardLabel.create`) both
pick through `TAG_AUTO_SWATCHES`, generated from here, and `core/tests/tag_auto_color_cases.json`
pins that they pick the same.
"""

import re

TAG_PALETTE = [
    {"hex": "#D8D8D8", "text": "#3f3f3f"},  # Light Grey
    {"hex": "#FFCBD3", "text": "#980017"},  # Pastel Red
    {"hex": "#FAC898", "text": "#5c2f04"},  # Pastel Orange
    {"hex": "#FDE388", "text": "#2c2c00"},  # Pastel Yellow
    {"hex": "#C5E3ED", "text": "#1e5162"},  # Pastel Blue
    {"hex": "#E3D2E3", "text": "#513251"},  # Pastel Purple
    {"hex": "#FFCBE3", "text": "#980046"},  # Pastel Pink
    {"hex": "#AEEEEE", "text": "#125858"},  # Pastel Aqua
    {"hex": "#A8C4F0", "text": "#0f2b57"},  # Pastel Indigo
    {"hex": "#B9DFC7", "text": "#20462e"},  # Pastel Green
    {"hex": "#E2C8F9", "text": "#4b0e81"},  # Pastel Lavender
    {"hex": "#FBA69C", "text": "#610e04"},  # Pastel Salmon
]

TAG_SWATCHES = [swatch["hex"] for swatch in TAG_PALETTE]


#: The neutral swatch. Never handed out automatically: on a tag it reads as "no colour".
TAG_NEUTRAL_SWATCH = TAG_SWATCHES[0]

#: The swatches a tag nobody coloured may be given, in rotation order.
TAG_AUTO_SWATCHES = [hex_ for hex_ in TAG_SWATCHES if hex_ != TAG_NEUTRAL_SWATCH]


def auto_swatch(index):
    """The automatic swatch at a rotating position — a record id, or a running count."""
    return TAG_AUTO_SWATCHES[index % len(TAG_AUTO_SWATCHES)]


_HEX = re.compile(r"^#([0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})$")


def tag_color(color, record_id):
    """The colour a tag is DRAWN in: the stored hex, else its automatic swatch.

    Not a hex (blank, or junk written through the API) means nobody chose one. Only a real
    record id earns an automatic swatch; a scalar tag (a JSON list of codes) has none and
    stays neutral.
    """
    if isinstance(color, str) and _HEX.match(color.strip()):
        digits = color.strip()[1:]
        if len(digits) == 3:
            digits = "".join(c * 2 for c in digits)
        return f"#{digits.upper()}"
    return auto_swatch(record_id) if isinstance(record_id, int) else TAG_NEUTRAL_SWATCH
