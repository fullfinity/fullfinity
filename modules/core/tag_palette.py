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
`core/tests/test_tag_palette.py` fails when the generated copy is stale. The server needs
it for one thing — handing a new label a colour nobody picked (`BoardLabel.create`).
"""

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


def swatch_for(index):
    """The swatch hex at a rotating position — how a label nobody coloured gets one."""
    return TAG_SWATCHES[index % len(TAG_SWATCHES)]
