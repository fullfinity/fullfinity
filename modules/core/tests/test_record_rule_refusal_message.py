# SPDX-License-Identifier: Apache-2.0
"""An access refusal reaches the user as a readable 403, never a "Server Error".

A record rule refusing a write used to raise Python's builtin `PermissionError` with
"User ID 7 is not allowed to perform 'update' on instance ID 42." — not a FullfinityError,
so the middleware served it as a 500 with a traceback modal, as if something had crashed,
and the sentence named ids instead of the record. The model-level ACL raised the same
builtin with the class name ("operations on model ContactCategory").

Both are now `AccessRuleError`, an `AccessError` (the 403 toast), naming the model's LABEL
and the record's display name. Both decision paths of a record rule are covered — one rule
answered from the row in memory, one asked of the database — because each raised on its own.
"""

from fullfinity.engine.base import AccessError, get_model
from fullfinity.engine.exceptions import AccessRuleError
from fullfinity.engine.models import elevate
from fullfinity.engine.testing import TestCase


class TestRecordRuleRefusalMessage(TestCase):
    ROLE = "core_internal"
    MODEL = "ContactCategory"  # _verbose_name "Contact Category"

    async def _grant(self):
        group = await get_model("Group").filter(identifier=self.ROLE).first()
        registry_row = await get_model("ModelRegistry").filter(name=self.MODEL).first()
        await get_model("ModelAccess").create(
            name=f"Test {self.MODEL} access", model=registry_row, group=group,
            read_perm=True, write_perm=True, create_perm=True, delete_perm=True,
        )

    async def _rule(self, expression, **perms):
        group = await get_model("Group").filter(identifier=self.ROLE).first()
        await get_model("RecordRule").create(
            name=f"Test rule on {self.MODEL}", model=self.MODEL, rule=expression,
            read_perm=perms.get("read", False), write_perm=True,
            create_perm=False, delete_perm=True, groups=[["link", [group.id]]],
        )

    async def _fixture(self, expression, name):
        with elevate():
            await self._grant()
            await self._rule(expression)
            record = await get_model(self.MODEL).create(name=name)
        await self.env.build_caches(only_user_registry=True)
        return record[0]

    def _assert_readable(self, refusal, verb, name):
        message = str(refusal)
        self.assertIsInstance(refusal, AccessError, "a refusal must be the 403 AccessError")
        self.assertEqual(message, f"You are not allowed to {verb} the Contact Category “{name}”.")
        for leak in ("ID", self.MODEL, str(self.env.user_id)):
            self.assertNotIn(leak, message)

    async def test_a_rule_answered_in_memory_names_the_record(self):
        record = await self._fixture("Q(id__lt=0)", "Wholesale")
        async with self.act_as_role(self.ROLE):
            with self.assertRaises(AccessRuleError) as caught:
                await record.update(color="#FFCBD3")
        self._assert_readable(caught.exception, "change", "Wholesale")

    async def test_a_rule_asked_of_the_database_names_the_record(self):
        record = await self._fixture("Q(name__ncontains='Locked')", "Locked Partners")
        async with self.act_as_role(self.ROLE):
            with self.assertRaises(AccessRuleError) as caught:
                await record.update(color="#FFCBD3")
        self._assert_readable(caught.exception, "change", "Locked Partners")

    async def test_a_refused_delete_says_delete(self):
        record = await self._fixture("Q(name__ncontains='Locked')", "Locked Resellers")
        async with self.act_as_role(self.ROLE):
            with self.assertRaises(AccessRuleError) as caught:
                await record.delete()
        self._assert_readable(caught.exception, "delete", "Locked Resellers")

    async def test_the_model_level_refusal_names_the_model_label(self):
        """No grant at all: `core_internal` may only read ContactCategory."""
        with elevate():
            record = (await get_model(self.MODEL).create(name="Distributors"))[0]
        async with self.act_as_role(self.ROLE):
            with self.assertRaises(AccessRuleError) as caught:
                await record.update(color="#FFCBD3")
        self.assertEqual(
            str(caught.exception), "You are not allowed to change Contact Category records."
        )
