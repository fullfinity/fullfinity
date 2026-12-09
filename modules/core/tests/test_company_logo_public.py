# SPDX-License-Identifier: Apache-2.0
"""A company's logo is a public file.

A website with no logo of its own draws its company's in the header, so the file is shown to
anonymous visitors; stored private, it was refused to any of them with no session. The field
is `public=True` now, and `migrations.make_company_logos_public` (ledger `data` id=80) makes
the logos uploaded before public too — this file is that entry's fixture.

Run: ./fullfinity-server -c config.yaml test --module core -k test_company_logo_public
"""
import base64

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import make_company_logos_public

PNG = base64.b64encode(
    bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
    )
).decode()


class TestCompanyLogoPublic(TestCase):
    async def test_an_uploaded_logo_is_public(self):
        company = await get_model("Company").filter().first()
        await company.update(image=f"logo.png;image/png;base64,{PNG}")
        company = await get_model("Company").filter(id=company.id).first()
        attachment = await get_model("Attachment").filter(id=company.image).first()
        self.assertTrue(attachment.is_public)

    async def test_migration_makes_existing_logos_public(self):
        """A logo stored private becomes public; any other private file is left alone, and a
        second run changes nothing."""
        Attachment = get_model("Attachment")
        company = await get_model("Company").filter().first()
        logo = await Attachment.create_from_file(PNG, "old-logo.png", is_public=False)
        unrelated = await Attachment.create_from_file(PNG, "contract.png", is_public=False)
        await company.update(image={"id": logo})
        await get_model("Company").flush()

        await make_company_logos_public(self.env)
        await make_company_logos_public(self.env)  # idempotent

        rows = {r["id"]: r["is_public"] for r in await self.env.conn.fetch(
            "SELECT id, is_public FROM attachment WHERE id = ANY($1::int[])", [logo, unrelated])}
        self.assertTrue(rows[logo])
        self.assertFalse(rows[unrelated], "an unrelated private attachment was made public")
