# SPDX-License-Identifier: Apache-2.0
"""A stored value is DATA. Reading a record must never substitute a translation for it.

The serializer used to look every Char/Text value up in the translation table, which is
keyed by English source text and therefore cannot tell a caption from a person's name.
"Admin" is a `UiMenu.category` choice — a real UI label that should be translated — and is
also what the administrator is called. So with Arabic active, reading the user handed the
edit form "إدارة", the form posted that back on save, and the English original was gone.
No error, no warning, nothing to revert to.

The damage is silent and permanent, and it gets MORE likely as translation coverage grows:
every new key is another word a customer might be called. The fix is that reads return what
is stored, full stop — translation happens in the layers that know a caption from a value
(field descriptions, view arch, menus, and the Selection widgets, which localize the LABEL
while the value stays canonical).

Run with:
    ./fullfinity-server -c config.yaml test --module core -k SerializeNeverTranslates
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.utils import get_cached_translations, serialize
from fullfinity.engine.testing import TestCase


class TestSerializeNeverTranslatesValues(TestCase):
    # Genuinely UI vocabulary AND a plausible name for a record — the whole collision.
    COLLIDING = "Admin"
    ARABIC = "إدارة"

    async def setUp(self):
        Language = get_model("Language")
        Translation = get_model("Translation")
        User = get_model("User")

        self.language = await Language.filter(code="ar").first()
        if not self.language:
            self.language = (await Language.create(code="ar", name="Arabic", direction="rtl"))[0]
        if not self.language.active:
            await self.language.update(active=True)

        # The label really is translated — that half is correct and must keep working.
        if not await Translation.filter(language=self.language.id, key=self.COLLIDING).first():
            await Translation.create(
                language=self.language.id, key=self.COLLIDING,
                source=self.COLLIDING, value=self.ARABIC,
            )

        self.user = (await User.create(
            name="Arabic Serializer Probe",
            email="ar-probe@example.com",
            language=self.language.id,
        ))[0]

    async def _assert_translations_are_live(self):
        """Guard against a vacuous pass.

        `serialize` only consults translations when the acting user has a non-English
        language. Without a user the map is empty and every assertion below would pass for
        the wrong reason — proving nothing about the fix. So first prove the machinery is
        loaded and does contain the colliding key.
        """
        translations = await get_cached_translations(self.env, "ar")
        self.assertTrue(translations, "no Arabic translations loaded — the test would be vacuous")
        self.assertEqual(
            translations.get(self.COLLIDING), self.ARABIC,
            "the colliding key is not translated, so this test could not detect the bug",
        )

    async def test_a_char_value_colliding_with_a_translation_is_returned_verbatim(self):
        """The exact reproduction: a record named "Admin", read while Arabic is active."""
        Contact = get_model("Contact")
        await self._assert_translations_are_live()
        contact = (await Contact.create(name=self.COLLIDING))[0]

        self.act_as(self.user)
        data = await serialize(contact, fields=["id", "name"])

        self.assertEqual(
            data["name"], self.COLLIDING,
            "the serializer substituted a translation for a stored value — an edit form "
            "posts this straight back, permanently overwriting the record",
        )

    async def test_the_read_then_save_round_trip_preserves_the_value(self):
        """What the form does: read, then write what was read. Must survive untouched."""
        Contact = get_model("Contact")
        await self._assert_translations_are_live()
        contact = (await Contact.create(name=self.COLLIDING))[0]

        self.act_as(self.user)
        data = await serialize(contact, fields=["id", "name"])
        await contact.update(name=data["name"])

        reread = await Contact.filter(id=contact.id).first()
        self.assertEqual(
            reread.name, self.COLLIDING, "a read-then-save round trip corrupted the record"
        )

    async def test_ordinary_data_is_untouched(self):
        """Control: nothing about non-colliding data changed."""
        Contact = get_model("Contact")
        contact = (await Contact.create(name="Zainab Al-Rashid"))[0]

        self.act_as(self.user)
        data = await serialize(contact, fields=["id", "name"])

        self.assertEqual(data["name"], "Zainab Al-Rashid")
