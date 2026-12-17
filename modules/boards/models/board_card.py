# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class BoardCard(Model):
    """One item on a board.

    Comments, attachments and followers are not modelled here — `_collaborate` gives the
    card the same discussion thread and file list every other record in the product has,
    which is a better answer than a card-shaped copy of them.
    """

    _verbose_name = "Card"
    _order_by = ["sequence ASC", "id ASC"]
    _collaborate = True
    _track = True
    _follow_fields = ["assignees"]

    name = Char(max_length=255, required=True, index=True, description="Title")
    description = Text(description="Description")
    sequence = Integer(default=10)

    board = ManyToOne("Board", related_name="cards", required=True, on_delete="CASCADE", description="Board")
    # Stored beside `board` rather than derived through it: this is the field the board
    # drags a card between, so it is the card's own state, and the constraint below is what
    # keeps the two honest.
    column = ManyToOne(
        "BoardColumn",
        related_name="cards",
        required=True,
        on_delete="CASCADE",
        description="Column",
        filter="Q(board=board)",
    )

    assignees = ManyToMany(
        "User",
        through="FkBoardCardAssignee",
        related_name="board_cards",
        description="Assignees",
        filter="Q(groups__identifier='core_internal')",
    )
    labels = ManyToMany(
        "BoardLabel",
        through="FkBoardCardLabel",
        related_name="cards",
        description="Labels",
        filter="Q(board=board)",
    )

    due_date = Date(description="Due Date")
    # Drawn as the card's edge accent on the board (`color_field` on the kanban).
    cover_color = Char(max_length=7, description="Card Colour")

    # A card is finished when it sits in a column that says so — one source of truth, and
    # the one the user actually manipulates (they drag the card, they don't tick a box that
    # then disagrees with which column it is in).
    is_done = Boolean(default=False, calculate="compute_is_done", store=False, description="Done")
    is_overdue = Boolean(
        default=False,
        calculate="compute_is_overdue",
        store=False,
        description="Overdue",
        hint="Past its due date and not yet in a completing column.",
    )

    @Model.calculate("column", "column__is_done")
    async def compute_is_done(self):
        for record in self:
            record.is_done = bool(record.column and record.column.is_done)

    @Model.calculate("due_date", "column", "column__is_done")
    async def compute_is_overdue(self):
        # Overdue by the board's company's day, not the server's.
        await self.fetch_related("board")
        todays = {}
        for record in self:
            company_id = record.board.company_id if record.board else None
            if company_id not in todays:
                todays[company_id] = await company_today(company_id)
            today = todays[company_id]
            done = bool(record.column and record.column.is_done)
            record.is_overdue = bool(record.due_date and record.due_date < today and not done)

    async def action_delete_card(self):
        """Throw the card away, from the card's own menu.

        Clicking a card opens it, so deleting one needs a door of its own — otherwise the
        only way to be rid of a card is to open it and find Remove in the drawer's footer.
        The button asks first.
        """
        name = self.name
        await self.delete()
        return {
            "type": "notify",
            "color": "green",
            "message": t("“{name}” has been deleted.", name=name),
        }

    @Model.validate("board", "column")
    async def check_column_belongs_to_board(self):
        """A card, its column and its board have to agree.

        Nothing in the UI can produce a disagreement — the picker is filtered and a drag
        moves a card within one board — but an import or an API call can, and the result is
        a card that belongs to one board and draws on another's. Rejected at the write
        rather than reconciled afterwards.
        """
        if not self.column:
            return
        await self.fetch_related("column")
        if self.column and self.column.board_id != self.board_id:
            raise ValidationError(
                t("“{column}” belongs to a different board.", column=self.column.name)
            )

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        # A card created from the board lands in its first column, so "add a card" is one
        # gesture rather than two. The board comes from the action's `default_board`.
        board = defaults.get("board")
        if not defaults.get("column") and board:
            # `defaults` carries a relational value as the RECORD (that is what the form
            # needs in order to label its picker), so the id has to be taken off it — a
            # record handed to a query parameter reaches the driver as a bind value and
            # fails there, not here.
            board_id = board if isinstance(board, int) else board.id
            Column = get_model("BoardColumn")
            first = await Column.filter(board__id=board_id).order_by("sequence ASC").first()
            if first:
                defaults["column"] = first
        return defaults


class FkBoardCardAssignee(Model):
    _verbose_name = "Card Assignee"
    _unique_together = [("card", "user")]

    card = ManyToOne("BoardCard", related_name="assignee_links", on_delete="CASCADE")
    user = ManyToOne("User", related_name="board_card_assignee_links", on_delete="CASCADE")


class FkBoardCardLabel(Model):
    _verbose_name = "Card Label"
    _unique_together = [("card", "label")]

    card = ManyToOne("BoardCard", related_name="label_links", on_delete="CASCADE")
    label = ManyToOne("BoardLabel", related_name="card_links", on_delete="CASCADE")
