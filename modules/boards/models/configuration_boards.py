# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationBoards(Model):
    """Boards configuration — the optional parts of a card."""

    __inherit__ = "Configuration"

    boards_use_labels = Boolean(
        default=True,
        description="Labels",
        hint="Colour-coded tags on cards, defined per board.",
        groups=["boards_manager_group"],
    )
    boards_use_card_limits = Boolean(
        default=False,
        description="Column Card Limits",
        hint="Warn when a column holds more cards than its limit allows.",
        groups=["boards_manager_group"],
    )
