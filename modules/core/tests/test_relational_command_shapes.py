# SPDX-License-Identifier: Apache-2.0
"""Guard: an O2M/M2M write that isn't command notation must FAIL, not do nothing.

`update(implied_groups=[g1, g2])` — a bare list of records, the most natural thing to write — used
to match the "already an instance, skip it" branch for every element inside `save_related`,
write nothing, and raise nothing. A bare list of ids did raise, but with
"Each command must be a list.": no model, no field, no valid shape.

Both are caller mistakes at the same boundary, so both are rejected there now
(`_validate_command_value`, called from create()'s and update()'s vals), and the message
names the field and shows the shapes.

The skip inside `save_related` stays: the save path legitimately hands it a RecordList of
already-hydrated children. This pins that the CALLER-facing paths reject, without asserting
anything about the internal one.

Also pins the verb table itself. Five sites used to enumerate it independently and two had
drifted — the dirty-field check listed five of seven, so a replace or clear written on a
loaded record was not recognised as a mutation instruction.

The verbs are words (link/unlink/delete/create/edit/set/clear), not the single letters this
used to use; `delete` vs `unlink` and `clear` vs `set` are the pairs whose letters gave no
hint which one was destructive.

Run: ./fullfinity-server -c config.yaml test --module core -k RelationalCommandShapes
"""

from fullfinity.engine.base import get_model, ValidationError
from fullfinity.engine.models import COMMAND_VERBS
from fullfinity.engine.testing import TestCase


class RelationalCommandShapesTest(TestCase):
    """The subject is `Group.implied_groups`, a plain M2M with no rule of its own.

    It used to be `User.groups`, which is where the bug was found — but a user must now hold
    a group from the mandatory "User Type" category, so `set`/`clear` on that relation are
    refused for a reason that has nothing to do with command notation. The shapes under test
    are the ENGINE's and are model-agnostic; the probe should be too.
    """

    async def _fixture(self):
        Group = get_model("Group")
        owner = (await Group.create(name="cmdshape_owner"))[0]
        g1 = (await Group.create(name="cmdshape_grp_1"))[0]
        g2 = (await Group.create(name="cmdshape_grp_2"))[0]
        return owner, g1, g2

    async def _linked(self, owner):
        fresh = await get_model("Group").filter(id=owner.id).first()
        await fresh.fetch_related("implied_groups")
        return {g.name for g in (fresh.implied_groups or [])}

    # --- the silent no-op ------------------------------------------------------------

    async def test_bare_record_list_raises_on_update(self):
        owner, g1, g2 = await self._fixture()
        with self.assertRaises(ValidationError) as caught:
            await owner.update(implied_groups=[g1, g2])
        message = str(caught.exception)
        self.assertIn("groups", message)
        self.assertIn("a list of records", message)
        # Nothing was written either — the point is that it neither wrote nor stayed quiet.
        self.assertNotIn("cmdshape_grp_1", await self._linked(owner))

    async def test_bare_id_list_raises_with_a_useful_message(self):
        owner, g1, g2 = await self._fixture()
        with self.assertRaises(ValidationError) as caught:
            await owner.update(implied_groups=[g1.id, g2.id])
        message = str(caught.exception)
        self.assertIn("Group.implied_groups", message)
        self.assertIn("a list of ids", message)
        self.assertIn('[["link", [ids]]]', message)

    async def test_bare_record_list_raises_on_create(self):
        Group = get_model("Group")
        group = (await Group.create(name="cmdshape_grp_create"))[0]
        with self.assertRaises(ValidationError):
            await Group.create(name="cmdshape_owner_2", implied_groups=[group])

    # --- the forms that must keep working ---------------------------------------------

    async def test_command_forms_still_write(self):
        owner, g1, g2 = await self._fixture()
        await owner.update(implied_groups=[["link", [g1.id, g2.id]]])
        self.assertEqual({"cmdshape_grp_1", "cmdshape_grp_2"} & await self._linked(owner),
                         {"cmdshape_grp_1", "cmdshape_grp_2"})

    async def test_scalar_payload_is_still_accepted(self):
        """`["link", 5]` and `["link", [5]]` are equivalent — normalization moved, it didn't go."""
        owner, g1, _ = await self._fixture()
        await owner.update(implied_groups=[["link", g1.id]])
        self.assertIn("cmdshape_grp_1", await self._linked(owner))

    async def test_replace_and_clear_are_recognised_commands(self):
        owner, g1, g2 = await self._fixture()
        await owner.update(implied_groups=[["set", [g1.id]]])
        self.assertEqual(await self._linked(owner), {"cmdshape_grp_1"})
        await owner.update(implied_groups=[["clear"]])
        self.assertEqual(await self._linked(owner), set())

    async def test_empty_list_is_a_noop_not_an_error(self):
        owner, _, _ = await self._fixture()
        await owner.update(implied_groups=[])  # must not raise

    # --- the command payload is not mutated in place ------------------------------------

    async def test_caller_list_is_not_mutated(self):
        """A shared constant passed twice must behave the same both times."""
        owner, g1, _ = await self._fixture()
        shared = [["link", g1.id]]
        await owner.update(implied_groups=shared)
        self.assertEqual(shared, [["link", g1.id]], "save_related rewrote the caller's list")

    # --- the verb table -----------------------------------------------------------------

    async def test_verb_table_is_complete(self):
        self.assertEqual(
            COMMAND_VERBS,
            {"create", "edit", "delete", "unlink", "link", "clear", "set"},
        )

    async def test_dirty_check_sees_every_verb(self):
        """`_is_command_array` listed five of seven; set and clear were invisible to it."""
        owner, _, _ = await self._fixture()
        for verb in ("link", "unlink", "create", "delete", "edit", "set"):
            self.assertTrue(owner._is_command_array([[verb, [1]]]), f"{verb} not recognised")
        self.assertTrue(owner._is_command_array([["clear"]]), "clear (one-element) not recognised")
        self.assertFalse(owner._is_command_array([1, 2]))
        self.assertFalse(owner._is_command_array(["not", "a", "command"]))

    async def test_unknown_verb_raises(self):
        owner, g1, _ = await self._fixture()
        with self.assertRaises(ValidationError):
            await owner.update(implied_groups=[["Z", [g1.id]]])

    async def test_the_old_letter_verbs_are_rejected(self):
        """One vocabulary, not two.

        The verbs used to be single letters. If any of them still resolved, the tree would be
        in the half-migrated state the rename existed to remove — a stale client or an
        un-migrated module would keep writing letters and nothing would say so. Every one of
        them must now be an unknown verb.
        """
        owner, g1, _ = await self._fixture()
        for letter in ("L", "U", "D", "C", "E", "R", "A"):
            try:
                await owner.update(implied_groups=[[letter, [g1.id]]])
            except ValidationError:
                continue
            self.fail(f"the old verb {letter!r} still resolves — two vocabularies are live")
        # Refused, not partially applied: none of them linked the group they named.
        self.assertNotIn("cmdshape_grp_1", await self._linked(owner))
