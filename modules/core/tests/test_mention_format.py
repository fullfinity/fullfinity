# SPDX-License-Identifier: Apache-2.0
"""A mention is stored ONE way: the chip the editors draw, `@Name` carrying the user id.

The record composer used to store a bare `@[12]` token, which nothing turned back into a name —
a note read "@[12] can you check this?" on the record and in emails — while chat stored the
chip. One format, read by one parser; the stored tokens are rewritten by
`mention_tokens_become_chips`.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestMentionFormat(TestCase):
    async def _user(self, name):
        return (await get_model("User").create(name=name, email=f"m-{uuid.uuid4().hex[:6]}@x.com"))[0]

    async def test_a_chip_mentions_its_user_and_only_them(self):
        """The name a chip SHOWS is not a second, typed mention: "@Ana Ruiz" must not also
        reach a colleague whose one-word name is "Ana"."""
        from fullfinity.modules.core.models.collaborate import parse_mentions, mention_chip

        ana_ruiz = await self._user("Ana Ruiz")
        await self._user("Ana")
        await ana_ruiz.fetch_related("contact")
        body = f"<p>{await mention_chip(ana_ruiz.id)} can you check?</p>"
        self.assertIn('data-id="%d"' % ana_ruiz.id, body)
        self.assertIn("@Ana Ruiz", body)
        self.assertEqual([c.id for c in await parse_mentions(body)], [ana_ruiz.contact.id])

    async def test_the_old_token_still_mentions(self):
        from fullfinity.modules.core.models.collaborate import parse_mentions

        user = await self._user("Token Person")
        await user.fetch_related("contact")
        self.assertEqual([c.id for c in await parse_mentions(f"hi @[{user.id}]")], [user.contact.id])

    async def test_stored_tokens_become_named_chips(self):
        from fullfinity.modules.core.migrations import mention_tokens_become_chips

        user = await self._user("Chip Person")
        contact = (await get_model("Contact").create(name="Mention Record"))[0]
        msg = (await get_model("Message").create(
            model="Contact", document=contact.id, message_type="Note",
            content=f"<p>@[{user.id}] please look</p>",
        ))[0]
        await mention_tokens_become_chips(type(self).env)
        content = (await get_model("Message").filter(id=msg.id).first()).content
        self.assertNotIn("@[", content)
        self.assertIn(f'data-id="{user.id}"', content)
        self.assertIn("@Chip Person", content)
