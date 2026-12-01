# SPDX-License-Identifier: Apache-2.0
"""A @Model.ui_effect must never persist — create/update/delete raise inside one.

A ui_effect runs against an UNSAVED, in-memory `new()` record on every form field
change (endpoint: perform_ui_effect) and its only job is to recompute dependent field
values in memory. Persisting from one would create/mutate rows the user never committed —
on every keystroke, elevated. The base create/update/delete check `ui_effect_ctx` (set
around the effect call in `trigger_ui_effects`) and raise InternalError if a write is
attempted. This locks that in:

  - a direct write while the flag is set raises (guard at the write layer),
  - the flag is scoped to the effect and does NOT leak (writes work before/after),
  - the real invocation path (`trigger_ui_effects`) trips the guard end-to-end.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k UiEffectNoPersist
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import InternalError
from fullfinity.engine.context import ui_effect_ctx


class TestUiEffectNoPersist(TestCase):
    async def test_create_raises_while_in_ui_effect(self):
        UserFilter = get_model("UserFilter")
        token = ui_effect_ctx.set(True)
        try:
            with self.assertRaises(InternalError):
                await UserFilter.create(name="ue_create")
        finally:
            ui_effect_ctx.reset(token)

    async def test_update_raises_while_in_ui_effect(self):
        UserFilter = get_model("UserFilter")
        rec = await UserFilter.create(name="ue_update", arch={"a": 1})
        token = ui_effect_ctx.set(True)
        try:
            with self.assertRaises(InternalError):
                await rec.update(arch={"a": 2})
        finally:
            ui_effect_ctx.reset(token)

    async def test_delete_raises_while_in_ui_effect(self):
        UserFilter = get_model("UserFilter")
        rec = await UserFilter.create(name="ue_delete")
        token = ui_effect_ctx.set(True)
        try:
            with self.assertRaises(InternalError):
                await rec.delete()
        finally:
            ui_effect_ctx.reset(token)
        # The record must survive — the write was refused, not half-applied.
        self.assertIsNotNone(await UserFilter.filter(id=rec.id).first())

    async def test_writes_work_outside_the_effect(self):
        # The flag is scoped; a normal write before/after an effect is unaffected.
        UserFilter = get_model("UserFilter")
        rec = await UserFilter.create(name="ue_normal")
        await rec.update(name="ue_normal_2")
        fresh = await UserFilter.filter(id=rec.id).first()
        self.assertEqual(fresh.name, "ue_normal_2")

    async def test_trigger_ui_effects_trips_guard_end_to_end(self):
        # Drive the REAL invocation path: a Contact ui_effect that tries to persist,
        # reached via trigger_ui_effects(), must raise — and must not leak the flag.
        Contact = get_model("Contact")

        async def _bad_effect(self):
            # An effect that wrongly writes instead of assigning self.<field>.
            await get_model("Contact").create(name="phantom_from_effect")

        original = Contact.onchange_entity_type
        Contact.onchange_entity_type = _bad_effect
        try:
            instance = await Contact.new({"name": "ue_e2e", "entity_type": "Company"}, False)
            with self.assertRaises(InternalError):
                await instance.trigger_ui_effects("entity_type")
        finally:
            Contact.onchange_entity_type = original

        # The flag was reset despite the effect raising — later writes still work.
        self.assertFalse(ui_effect_ctx.get())
        rec = await Contact.create(name="ue_after_e2e")
        self.assertIsNotNone(await Contact.filter(id=rec.id).first())
        # No phantom record leaked from the refused write.
        self.assertIsNone(await Contact.filter(name="phantom_from_effect").first())
