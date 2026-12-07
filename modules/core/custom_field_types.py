# SPDX-License-Identifier: Apache-2.0
"""The field types a person is OFFERED when defining a custom field — one list.

`CustomField.field_type` accepts more than this (BigInt, JSON, OneToOne, Binary): those stay
valid for code and the API. What is offered is what has a clear use on a business form and a
widget that draws it. Binary in particular is raw bytes with no widget — File is the upload.

Read by the Developer screens (their `choices`, pinned to this list by
`core/tests/test_custom_field_types_offered.py`) and by Builder's field editor, which receives
it in the generated shared vocabulary (`fullfinity-server --rebuild`). It used to be two
hand-kept lists that disagreed: Builder's editor offered all seventeen types, a server route
nothing called listed twelve.

Each entry: (type, label, icon). The label is what a person reads — never the type name.
"""

OFFERED_FIELD_TYPES = (
    ("Char", "Text", "Type"),
    ("Text", "Long Text", "AlignLeft"),
    ("Integer", "Whole Number", "Hash"),
    ("Float", "Decimal Number", "Hash"),
    ("Monetary", "Amount", "DollarSign"),
    ("Boolean", "Yes / No", "CheckSquare"),
    ("Date", "Date", "Calendar"),
    ("Datetime", "Date & Time", "CalendarClock"),
    ("Selection", "Dropdown", "ChevronDown"),
    ("ManyToOne", "Link to a Record", "Link"),
    ("ManyToMany", "Links to Records", "Link2"),
    ("OneToMany", "List of Related Records", "GitBranch"),
    ("File", "File", "Paperclip"),
)

OFFERED_TYPE_NAMES = tuple(entry[0] for entry in OFFERED_FIELD_TYPES)
