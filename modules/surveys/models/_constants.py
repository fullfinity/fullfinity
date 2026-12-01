# SPDX-License-Identifier: Apache-2.0
"""Shared, human-readable constants for the surveys engine.

Prefixed with ``_`` so it is NOT picked up by model discovery — it is a plain
helper module imported relatively by the survey model files.

Every Selection value in this file is the readable label shown verbatim in the
dropdown, seeded in YAML and compared in dispatch code (per the project's
"selection values are human-readable text" rule). The type-grouping frozensets
below are the single source of truth for "how does this question type behave" —
which storage column it uses, whether it carries choices, whether it is graded.
"""

# --- Question types (the coverage bar — the full palette) --------------------
SINGLE_CHOICE = "Single Choice"
MULTIPLE_CHOICE = "Multiple Choice"
DROPDOWN = "Dropdown"
SHORT_TEXT = "Short Text"
LONG_TEXT = "Long Text"
NUMBER = "Number"
DATE = "Date"
DATETIME = "Datetime"
SCALE = "Scale"
NPS = "NPS"
MATRIX = "Matrix"
RANKING = "Ranking"
FILE_UPLOAD = "File Upload"

QUESTION_TYPES = [
    SINGLE_CHOICE, MULTIPLE_CHOICE, DROPDOWN,
    SHORT_TEXT, LONG_TEXT, NUMBER,
    DATE, DATETIME, SCALE, NPS,
    MATRIX, RANKING, FILE_UPLOAD,
]

# --- Structural row kind (display_type) --------------------------------------
# A row is either a real Question or a Section heading. A Section collects no
# answer; it groups the questions that follow it and — when the survey opts into
# "sections as pages" — starts a new page in the taking flow. (Mirrors the
# sale-order line display_type; notes are intentionally not used here.)
DISPLAY_TYPE_QUESTION = "Question"
DISPLAY_TYPE_SECTION = "Section"
DISPLAY_TYPE_CHOICES = [DISPLAY_TYPE_QUESTION, DISPLAY_TYPE_SECTION]

# Types whose answer is a set/ordering of SurveyChoice options.
SINGLE_SELECT_TYPES = frozenset({SINGLE_CHOICE, DROPDOWN})
MULTI_SELECT_TYPES = frozenset({MULTIPLE_CHOICE})
CHOICE_TYPES = SINGLE_SELECT_TYPES | MULTI_SELECT_TYPES          # radio / checkbox / dropdown
# Matrix columns and Ranking items are ALSO SurveyChoice rows.
USES_CHOICES = CHOICE_TYPES | frozenset({MATRIX, RANKING})

TEXT_TYPES = frozenset({SHORT_TEXT, LONG_TEXT})
NUMBER_TYPES = frozenset({NUMBER, SCALE, NPS})
DATE_TYPES = frozenset({DATE, DATETIME})

# Types eligible for automatic quiz grading. Matrix / Ranking / Date / File /
# NPS are collected but not auto-scored (no single "correct" answer concept).
SCORABLE_TYPES = CHOICE_TYPES | TEXT_TYPES | frozenset({NUMBER, SCALE})

# --- Other Selections --------------------------------------------------------
ACCESS_MODES = ["Anyone with the link", "Invited only", "Logged-in users"]
ONE_RESPONSE_MODES = ["Unlimited", "One per invitation", "One per email"]
SCORING_MODES = ["No scoring", "Total points", "Percentage"]
SURVEY_STATES = ["Draft", "Open", "Closed"]
SCALE_STYLES = ["Number", "Stars"]

RESPONSE_STATES = ["In Progress", "Completed"]
INVITE_STATES = ["Draft", "Sent", "Opened", "Started", "Completed", "Bounced"]

# Branching operators (compared against the trigger question's answer).
TRIGGER_OPERATORS = ["Is", "Is Not", "Contains", "Is Empty"]

# How long after a sitting's deadline a submission still counts as on time: the page posts the
# answers the moment the clock reaches zero, and the request needs a moment to arrive.
SITTING_GRACE_SECONDS = 60
