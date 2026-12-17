# SPDX-License-Identifier: Apache-2.0
"""The rules that make a board a board rather than a kanban of a model.

The one that matters most is that a column belongs to ONE board. Everything else in the
app follows from it: the lanes the board draws, the picker on a card, what a duplicate
copies. It is also the rule nothing else enforces — the UI cannot produce a violation
(the picker is filtered, a drag stays within one board), so an import or an API call is
the only way in, and the damage is silent: a card that belongs to one board and draws on
another's.

Run with:
    ./fullfinity-server -c config.yaml test --module boards
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.modules.core.tag_palette import TAG_AUTO_SWATCHES, TAG_NEUTRAL_SWATCH
from fullfinity.engine.exceptions import ValidationError
from fullfinity.engine.testing import TestCase


class TestBoardStructure(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Board = get_model("Board")
        Column = get_model("BoardColumn")
        cls.company = await get_model("Company").filter().first()

        cls.board = (await Board.create(name="Structure A", company=cls.company.id))[0]
        cls.other = (await Board.create(name="Structure B", company=cls.company.id))[0]

        cls.todo = (await Column.create(name="To Do", board=cls.board.id, sequence=10))[0]
        cls.done = (
            await Column.create(name="Done", board=cls.board.id, sequence=20, is_done=True)
        )[0]
        cls.other_column = (await Column.create(name="Backlog", board=cls.other.id))[0]

    async def test_a_card_cannot_take_another_boards_column(self):
        Card = get_model("BoardCard")
        with self.assertRaises(ValidationError):
            await Card.create(name="Trespasser", board=self.board.id, column=self.other_column.id)

    async def test_a_card_cannot_be_moved_onto_another_boards_column(self):
        """The same rule on the update path — not only at create."""
        Card = get_model("BoardCard")
        card = (await Card.create(name="Mover", board=self.board.id, column=self.todo.id))[0]
        with self.assertRaises(ValidationError):
            await card.update(column=self.other_column.id)

    async def test_a_column_of_this_board_is_accepted(self):
        Card = get_model("BoardCard")
        card = (await Card.create(name="Resident", board=self.board.id, column=self.todo.id))[0]
        self.assertEqual(card.column_id, self.todo.id)


class TestCardDerivedState(TestCase):
    """A card is finished because of WHERE IT IS, not because of a second flag that can
    disagree with the column it sits in."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Board = get_model("Board")
        Column = get_model("BoardColumn")
        Card = get_model("BoardCard")
        cls.company = await get_model("Company").filter().first()

        cls.board = (await Board.create(name="Derived", company=cls.company.id))[0]
        cls.open_column = (await Column.create(name="Doing", board=cls.board.id, sequence=10))[0]
        cls.done_column = (
            await Column.create(name="Shipped", board=cls.board.id, sequence=20, is_done=True)
        )[0]

        yesterday = date.today() - timedelta(days=1)
        cls.late = (
            await Card.create(
                name="Late", board=cls.board.id, column=cls.open_column.id, due_date=yesterday
            )
        )[0]
        cls.shipped_late = (
            await Card.create(
                name="Shipped late",
                board=cls.board.id,
                column=cls.done_column.id,
                due_date=yesterday,
            )
        )[0]

    async def _read(self, card):
        return await get_model("BoardCard").filter(id=card.id).first()

    async def test_a_card_in_a_completing_column_is_done(self):
        self.assertTrue((await self._read(self.shipped_late)).is_done)
        self.assertFalse((await self._read(self.late)).is_done)

    async def test_overdue_stops_at_the_finish_line(self):
        """Past its date and still open is overdue; past its date and finished is not."""
        self.assertTrue((await self._read(self.late)).is_overdue)
        self.assertFalse(
            (await self._read(self.shipped_late)).is_overdue,
            "a finished card is not overdue, however late it was",
        )

    async def test_moving_a_card_changes_its_standing(self):
        card = await self._read(self.late)
        await card.update(column=self.done_column.id)
        moved = await self._read(self.late)
        self.assertTrue(moved.is_done)
        self.assertFalse(moved.is_overdue)



class TestBoardDuplicate(TestCase):
    """Duplicating a board copies its SHAPE, not its work.

    The distinction is the reason `cards` is not cloneable while `columns` and `labels`
    are: "another board like this one" is a template, and a duplicate that also minted a
    second copy of every live card would be a surprise nobody asked for.
    """

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Board = get_model("Board")
        Column = get_model("BoardColumn")
        Label = get_model("BoardLabel")
        Card = get_model("BoardCard")
        cls.company = await get_model("Company").filter().first()

        cls.board = (await Board.create(name="Template", company=cls.company.id))[0]
        cls.column = (await Column.create(name="Intake", board=cls.board.id))[0]
        await Label.create(name="Urgent", board=cls.board.id, color="#FAC898")
        await Card.create(name="Live work", board=cls.board.id, column=cls.column.id)

        cls.copy = await cls.board.clone()

    async def test_the_copy_has_its_own_columns(self):
        Column = get_model("BoardColumn")
        copied = await Column.filter(board__id=self.copy.id).all()
        self.assertEqual(
            [c.name for c in copied], ["Intake"], "the workflow is what a duplicate is for"
        )
        self.assertNotEqual(
            copied[0].id, self.column.id, "a copied column must be the copy's own row"
        )

    async def test_the_copy_has_its_own_labels(self):
        Label = get_model("BoardLabel")
        self.assertEqual(
            [l.name for l in await Label.filter(board__id=self.copy.id).all()], ["Urgent"]
        )

    async def test_the_copy_starts_empty_of_cards(self):
        Card = get_model("BoardCard")
        self.assertEqual(
            await Card.filter(board__id=self.copy.id).count(),
            0,
            "duplicating a board must not manufacture a second copy of live work",
        )


class TestBoardScreenAction(TestCase):
    """Opening a board hands the kanban both halves of its scope: the cards it lists, and
    the board its LANES belong to. The second is `default_board`, which is what
    `group_scope: board` on the view resolves against — without it the board would draw
    every other board's columns."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.company = await get_model("Company").filter().first()
        cls.board = (await get_model("Board").create(name="Opener", company=cls.company.id))[0]

    async def test_the_action_scopes_both_the_cards_and_the_lanes(self):
        action = await self.board.action_open_board()
        self.assertIn(str(self.board.id), action.get("global_filter") or "")
        self.assertEqual((action.get("ctx") or {}).get("default_board"), self.board.id)


class TestBoardFormDefaults(TestCase):
    """A relational default must be the RECORD, not its id.

    `Model.new` hydrates the default in memory for the new-record form, and an id hydrates
    into a stub with no name — so the owner picker renders the raw record number, and the
    transient row is never re-queryable to resolve the label afterwards. It reached a
    running form as a red error screen rather than a wrong-looking value, which is why it
    is pinned here: the model-layer create path is perfectly happy with an id and says
    nothing.
    """

    async def test_the_owner_default_is_a_named_record(self):
        Board = get_model("Board")
        instance = await Board.new({})
        owner = instance.owner

        self.assertIsNotNone(owner, "a new board prefills its owner with the current user")
        self.assertFalse(
            isinstance(owner, int),
            "a bare id has no label — the picker would show the raw record number",
        )
        self.assertTrue(
            owner.name, "the prefilled owner must carry a name for the picker to render"
        )


class TestLabelColours(TestCase):
    """A label without a colour is the one thing a label cannot be.

    The chip falls back to grey, so three labels on a card become indistinguishable — which
    is the entire job of a label. Rotating by how many the board already has means the first
    several come out distinct without anyone choosing.
    """

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.company = await get_model("Company").filter().first()
        cls.board = (await get_model("Board").create(name="Palette", company=cls.company.id))[0]

    async def test_a_label_always_gets_a_colour(self):
        """A label nobody coloured gets an automatic swatch — a hex the picker can show as
        selected, and never the neutral grey, which on a label reads as "not coloured"."""
        Label = get_model("BoardLabel")
        made = await Label.create([{"name": f"G{i}", "board": self.board.id} for i in range(12)])
        for label in made:
            self.assertIn(label.color, TAG_AUTO_SWATCHES)
            self.assertNotEqual(label.color, TAG_NEUTRAL_SWATCH)

    async def test_consecutive_labels_differ(self):
        Label = get_model("BoardLabel")
        board = (await get_model("Board").create(name="Palette B", company=self.company.id))[0]
        made = [
            (await Label.create(name=f"L{i}", board=board.id))[0].color
            for i in range(4)
        ]
        self.assertEqual(len(set(made)), 4, f"labels should not repeat a colour this early: {made}")

    async def test_labels_created_in_ONE_call_differ(self):
        """The regression: a batch is not inserted yet while it is being prepared.

        Counting the board's existing labels per record returns the same number for every
        record in the batch, so all four came out as colour 0 — which is what seeding a
        board with its labels in one call actually did, while creating them one at a time
        (as the test above does) looked perfect.
        """
        Label = get_model("BoardLabel")
        board = (await get_model("Board").create(name="Palette C", company=self.company.id))[0]
        made = await Label.create(
            [{"name": f"B{i}", "board": board.id} for i in range(4)]
        )
        colours = [label.color for label in made]
        self.assertEqual(
            len(set(colours)), 4, f"a batch must rotate like any other create: {colours}"
        )

    async def test_a_batch_continues_from_what_exists(self):
        """A second batch does not restart the palette on top of the first."""
        Label = get_model("BoardLabel")
        board = (await get_model("Board").create(name="Palette D", company=self.company.id))[0]
        first = await Label.create([{"name": "one", "board": board.id}])
        second = await Label.create([{"name": "two", "board": board.id}])
        self.assertNotEqual(first[0].color, second[0].color)

    async def test_a_chosen_colour_is_kept(self):
        """A default fills a gap; it never overwrites an answer."""
        Label = get_model("BoardLabel")
        label = (await Label.create(name="Mine", board=self.board.id, color="#AEEEEE"))[0]
        self.assertEqual(label.color, "#AEEEEE")
