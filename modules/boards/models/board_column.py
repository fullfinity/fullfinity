# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class BoardColumn(Model):
    """One lane on one board.

    A column belongs to its board rather than to a shared list, which is what separates a
    board from a stage-driven app: "In Review" on the launch board has nothing to do with
    the hiring board, and neither should appear on the other. The Kanban view scopes its
    lanes to the board being viewed (`group_scope: board`) and lets them be added and
    renamed on the spot (`group_editable: true`) — see views/board_card_views.yaml.
    """

    _verbose_name = "Column"
    _order_by = ["sequence ASC"]

    name = Char(max_length=100, required=True, description="Column Name")
    # Written by the board's own drag-to-reorder, and read back to order the lanes.
    sequence = Integer(default=10)
    board = ManyToOne("Board", related_name="columns", required=True, on_delete="CASCADE", description="Board")

    fold = Boolean(default=False, description="Collapsed by Default")
    is_done = Boolean(
        default=False,
        description="Completes the Card",
        hint="Cards in this column count as finished. A board can have more than one.",
    )
    # 0 is off rather than a nullable "no limit": a limit is a number, and "how many at
    # once" reads more clearly as zero-means-unbounded than as an empty box.
    wip_limit = Integer(
        default=0,
        min_value=0,
        description="Card Limit",
        hint="Warn once the column holds more than this many cards. 0 for no limit.",
    )

    card_count = Integer(aggregate=Count("cards"), store=False, description="Cards")
    # The limit the BOARD applies: the column's Card Limit while the Column Card Limits
    # setting is on, else 0 (none). One answer, on the server, so the board never has to
    # know the setting exists — it reads this and `card_count` off the group rows it
    # already fetches (the kanban's `column_limit`, views/board_card_views.yaml).
    #
    # A limit WARNS, it never refuses a card. A column over its limit is the signal that
    # work is piling up there, and the person who has to move a card into it (a fix that
    # must go to Review now) is the person least served by a board that will not let them.
    # So the board highlights the column and says so when a move tips it over; the move
    # itself always lands.
    card_limit = Integer(
        default=0,
        calculate="compute_card_limit",
        store=False,
        description="Applied Card Limit",
    )

    @Model.calculate("wip_limit")
    async def compute_card_limit(self):
        # One read for the whole page of columns — the setting is install-wide.
        enabled = await get_model("Configuration").get_config("boards_use_card_limits")
        for record in self:
            record.card_limit = record.wip_limit if enabled else 0
