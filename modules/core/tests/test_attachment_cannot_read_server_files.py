# SPDX-License-Identifier: Apache-2.0
"""An attachment can only ever name a file inside the filestore.

`checksum` and `filepath` locate an attachment's bytes, and both are ordinary columns any
employee can write. `checksum = "../../../../etc/passwd"` walked out of the store (the key was
joined onto the filestore root unchecked), and a legacy row's absolute `filepath` was read at
face value — so creating a public attachment and downloading it served any file on the server,
config.yaml with its secrets included. Refused on write, and refused again on read.

Run: ./fullfinity-server -c config.yaml test --module core -k cannot_read_server_files
"""
from fullfinity.engine import filestore
from fullfinity.engine.base import ValidationError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import attachment_bytes


class TestAttachmentCannotReadServerFiles(TestCase):
    async def test_a_traversal_checksum_is_refused(self):
        with self.assertRaises(ValidationError):
            await get_model("Attachment").create(
                name="x", is_public=True, checksum="../../../../../../../../etc/passwd")

    async def test_an_absolute_or_escaping_filepath_is_refused(self):
        for bad in ("/etc/passwd", "db/../../../etc/passwd"):
            with self.assertRaises(ValidationError):
                await get_model("Attachment").create(name="x", filepath=bad)

    async def test_the_store_refuses_keys_that_leave_it(self):
        for bad in ("../x", "db/../../x", "/etc/passwd", "db//x", "db\\x"):
            with self.assertRaises(ValueError):
                filestore.safe_key(bad)
        with self.assertRaises(ValueError):
            filestore.relative_path("db", "../../../../etc/passwd")

    async def test_a_row_already_holding_a_bad_value_reads_nothing(self):
        """Belt and braces: a legacy row (or one written past the model) still cannot read out."""
        Attachment = get_model("Attachment")
        att = (await Attachment.create(name="legacy"))[0]
        from fullfinity.engine.models import Model

        await Model.flush()
        await self.env.conn.execute(
            f'UPDATE "{Attachment._table_name}" SET checksum = NULL, filepath = $1 WHERE id = $2',
            "/etc/passwd", att.id)
        fresh = await Attachment.filter(id=att.id).first()
        self.assertIsNone(await attachment_bytes(fresh))
