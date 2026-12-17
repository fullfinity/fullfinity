# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.modules.core.tag_palette import auto_swatch


class Board(Model):
    """A working surface with columns of its own.

    The distinction from a project is deliberate and is the whole reason this app exists:
    a project has a manager, a schedule, milestones and billable time, and its stages are
    an organisation's standard workflow. A board has none of that. It is somewhere to put
    a handful of cards under headings invented on the spot — a launch checklist, an office
    move, a hiring round — and its columns belong to it alone.
    """

    _verbose_name = "Board"
    _order_by = ["sequence ASC", "name ASC"]
    _collaborate = True
    _track = True
    _follow_fields = ["owner", "members"]

    name = Char(max_length=255, required=True, index=True, description="Board Name")
    description = Text(description="Description")
    sequence = Integer(default=10)
    color = Char(max_length=7, description="Colour", hint="Shown on the board's card in the board list.")

    owner = ManyToOne(
        "User",
        related_name="owned_boards",
        description="Owner",
        on_delete="SET NULL",
        # The RECORD, never its id: a new-record form hydrates a relational default in
        # memory, and an id hydrates into a stub with no name — the picker would render the
        # raw record number, and the transient row is not re-queryable to fix it later.
        default=lambda self: get_current_user(self),
        filter="Q(groups__identifier='core_internal')",
    )
    members = ManyToMany(
        "User",
        through="FkBoardMember",
        related_name="boards",
        description="Members",
        filter="Q(groups__identifier='core_internal')",
    )

    # Who can open it. A board is somewhere people put half-formed work, so the private
    # case is the one that has to be honest — the record rule in security.yaml enforces it.
    visibility = Selection(
        choices=["Private", "Team"],
        default="Private",
        max_length=20,
        description="Visibility",
        hint="Private: only the owner and members.\nTeam: every internal user can open it.",
    )

    # A board is raised BY a company, so it takes the one its creator is acting for. Unlike
    # master data (products, contacts) it is not the group's shared reference — one entity's
    # office move is not another's.
    company = ManyToOne(
        "Company",
        related_name="boards",
        description="Company",
        on_delete="CASCADE",
        required=True,
        default=lambda self: get_user_company(self),
    )

    # Structure is owned by the board and is what a duplicate is FOR — copying a board
    # means copying its shape (its columns and its labels) to start something similar.
    # The cards are the work itself and are deliberately left behind: duplicating a board
    # should not silently mint a second copy of every live item on it.
    columns = OneToMany("BoardColumn", related_name="board", description="Columns", clone=True)
    labels = OneToMany("BoardLabel", related_name="board", description="Labels", clone=True)
    cards = OneToMany("BoardCard", related_name="board", description="Cards")

    # Grouped by the database, one row per board — never a query per row (see the
    # calculated-field rule).
    card_count = Integer(aggregate=Count("cards"), store=False, description="Cards")

    async def action_open_board(self):
        """Open this board's cards — the board screen itself, and what clicking a board on
        the shelf runs (`open_method` on the kanban).

        The columns come from `group_scope` on that view, which resolves against the
        `default_board` set here; the same key gives a card added on the board the right
        board without anyone picking one.
        """
        await self._ensure_columns()
        return await get_action(
            identifier="board_card_action",
            global_filter=f"Q(board__id={self.id})",
            replace_filter=True,
            ctx={"default_board": self.id},
        )

    async def action_edit_board(self):
        """Open this board's SETTINGS — its name, members, visibility, columns and labels.

        Reachable from the card's own menu because the card itself opens the board: once
        clicking goes to the work, the settings need a door of their own or they have none.
        """
        # By IDENTIFIER, not `model=`. With a `record_id` given, `model=` resolves no
        # action at all — so the views come from whatever the model composition offers and
        # the record opens in the wrong form entirely (here: the two-field quick-create,
        # with owner, company, colour, members and every tab simply absent). Naming the
        # action is what guarantees its own form view and its `action_ctx`.
        return await get_action(identifier="board_action", record_id=self.id)

    async def action_delete_board(self):
        """Delete the board and everything on it.

        The cards, columns and labels go with it — they are parts of the board, not records
        with a life outside it (every one of them is CASCADE). The button asks first.
        """
        name = self.name
        await self.delete()
        return {
            "type": "notify",
            "color": "green",
            "message": t("“{name}” has been deleted.", name=name),
        }

    async def _ensure_columns(self):
        """A board with no columns is not a board — it is a blank screen.

        Seeded on OPEN rather than on create because create is not one path: the quick-create
        form, the settings form, an import and the API all make boards, and every one of them
        has to produce something you can drag a card across. Doing it here covers all four
        without any of them having to remember.

        Only ever fills an empty board, so it cannot disturb one that already has a workflow
        — including the demo boards, whose columns are the whole point of them.

        Under a lock because "look, then write" is not one step: opening a board twice in
        quick succession — which is exactly what a person does when a click gives them no
        feedback — had both calls read zero columns and both seed a set, leaving a board
        with To Do, To Do, Doing, Doing, Done, Done.
        """
        env = env_ctx.get()
        Column = get_model("BoardColumn")
        async with env.valstore("boards").lock(f"seed-columns:{self.id}"):
            if await Column.filter(board__id=self.id).count():
                return
            await self._create_starter_columns(Column)

    async def _create_starter_columns(self, Column):
        await Column.create(
            [
                {"name": t("To Do"), "board": self.id, "sequence": 10},
                {"name": t("Doing"), "board": self.id, "sequence": 20},
                {"name": t("Done"), "board": self.id, "sequence": 30, "is_done": True},
            ]
        )


class FkBoardMember(Model):
    _verbose_name = "Board Member"
    _unique_together = [("board", "user")]

    board = ManyToOne("Board", related_name="member_links", on_delete="CASCADE")
    user = ManyToOne("User", related_name="board_member_links", on_delete="CASCADE")


class BoardLabel(Model):
    """A coloured tag, defined per board.

    Per board rather than global because a label's whole job is to mean something on the
    board it is used on — "Blocked" on a hiring board and on a launch board are not the
    same list to choose from, and one shared list would grow to include everyone's.
    """

    _verbose_name = "Label"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=100, required=True, description="Label")
    # A swatch from the tag palette (`core/tag_palette.py`), stored as its hex — the same
    # shape as every other colour field, so the label's own form edits it with `ColorInput`
    # and the swatch popover on a MultiCombo chip writes the same value.
    color = Char(max_length=7, description="Colour", hint="A swatch from the tag palette.")
    sequence = Integer(default=10)
    board = ManyToOne("Board", related_name="labels", required=True, on_delete="CASCADE", description="Board")

    async def create(cls, records):
        """Give a label a colour when the author did not pick one.

        A colourless label is the one thing a label cannot be: the same swatch for everything
        means three labels on a card are indistinguishable, which is their entire job.
        Rotating through the automatic swatches (`auto_swatch`, never the neutral grey) by
        how many the board already has makes the first several come out distinct without
        anyone choosing — and the user can still change any of them from the chip or the
        label's form.

        Only fills a GAP: a colour the caller chose is their answer, and overwriting it here
        would discard it with nothing raised anywhere.
        """
        Label = get_model("BoardLabel")
        # Counted once per board, then advanced per record. `records` is a BATCH and none of
        # it is inserted yet, so re-counting per record returns the same number every time
        # and hands the whole batch the same colour — which is exactly what a board seeded
        # with four labels at once got.
        taken = {}
        for record in records:
            if record.get("color"):
                continue
            board = record.get("board")
            # A relational value arrives as either a record or an id depending on the path
            # that built it (a form hands over the record, an API call the id).
            board_id = board if isinstance(board, int) else (board.id if board else None)
            if board_id not in taken:
                taken[board_id] = (
                    await Label.filter(board__id=board_id).count() if board_id else 0
                )
            record["color"] = auto_swatch(taken[board_id])
            taken[board_id] += 1
        return await super().create(records)
