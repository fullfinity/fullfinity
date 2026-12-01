# SPDX-License-Identifier: Apache-2.0
"""A `default_<relation>` in the context is resolved to the RECORD, from either shape of id.

The form path needs the record: `Model.new` hydrates a default in memory, and an id becomes
an `{id}`-only stub with no display name — so the picker has nothing to label itself with and
the field refuses to render, blaming whoever declared the default. The transient row is never
re-queryable, so nothing can fix it afterwards.

Hydration used to require a Python `int`. A context reaches `_default_get` from several
places and not all of them preserve types — anything that has been through a URL arrives as
text — and an unhydrated id raises NOTHING on the way: it is set as the default, travels to
the client, and fails there. That is the whole failure mode this pins shut.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestRelationalDefaultHydration(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.company = await get_model("Company").create(name="Hydration Co")

    async def _default_company(self, value):
        User = get_model("User")
        defaults = await User._default_get({"default_default_company": value})
        return defaults.get("default_company")

    async def test_an_integer_id_resolves_to_the_record(self):
        resolved = await self._default_company(self.company.id)
        self.assertFalse(isinstance(resolved, int), "an id has no name to render")
        self.assertEqual(resolved.name, "Hydration Co")

    async def test_a_numeric_string_resolves_too(self):
        """The regression: a context that has been through a URL carries text."""
        resolved = await self._default_company(str(self.company.id))
        self.assertFalse(
            isinstance(resolved, (int, str)),
            "a string id left unresolved reaches the form as a stub with no name",
        )
        self.assertEqual(resolved.name, "Hydration Co")

    async def test_a_boolean_is_not_an_id(self):
        """`True` is an int in Python, and record 1 is not what it means."""
        User = get_model("User")
        defaults = await User._default_get({"default_service_account": True})
        self.assertIs(defaults.get("service_account"), True)
