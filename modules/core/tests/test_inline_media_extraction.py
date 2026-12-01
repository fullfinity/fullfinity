# SPDX-License-Identifier: Apache-2.0
"""
Images inlined in a rich-text field become attachments on the record's first save.

A record that has not been saved has no id, so there is nothing for the editor to attach a
dropped image to — it embeds the bytes in the HTML as a `data:` URI instead, because refusing
the image until the user goes and saves is not an acceptable answer. Left there, the bytes sit
in a text column, are re-sent on every read, and get none of the access checks or thumbnail
renditions a real attachment has.

Create is the earliest moment an attachment can exist, so that is where the conversion runs.
These pin both halves: the image really does become an Attachment row, and the stored HTML
really does stop carrying it.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.inline_media import carries_inline_image


# 1x1 transparent PNG, as a browser would hand it to us.
PNG_DATA_URI = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class TestInlineMediaExtraction(TestCase):
    _counter = 0

    async def _record_with_html(self, html):
        # A CannedResponse is the smallest model here with a writable Text field the rich-text
        # editor actually drives — `body` is authored in exactly this editor.
        TestInlineMediaExtraction._counter += 1
        return await get_model("CannedResponse").create(
            shortcut=f"inline{TestInlineMediaExtraction._counter}", body=html
        )

    async def _attachments_for(self, record):
        return await get_model("Attachment").filter(model="CannedResponse", record=record.id).all()

    async def test_inline_image_becomes_an_attachment(self):
        record = await self._record_with_html(f'<p><img src="{PNG_DATA_URI}"></p>')
        attachments = await self._attachments_for(record[0])
        self.assertEqual(len(attachments), 1, "the embedded image should have been stored")
        self.assertEqual(attachments[0].mimetype, "image/png")

    async def test_stored_html_stops_carrying_the_bytes(self):
        record = await self._record_with_html(f'<p><img src="{PNG_DATA_URI}"></p>')
        saved = await get_model("CannedResponse").filter(id=record[0].id).first()
        self.assertNotIn(
            "data:image/",
            saved.body,
            "the data URI must be gone, or nothing was actually saved by converting it",
        )
        self.assertIn("/filestore/view/", saved.body)

    async def test_the_rewritten_src_points_at_the_attachment_it_made(self):
        record = await self._record_with_html(f'<p><img src="{PNG_DATA_URI}"></p>')
        saved = await get_model("CannedResponse").filter(id=record[0].id).first()
        attachments = await self._attachments_for(record[0])
        self.assertIn(f"/filestore/view/{attachments[0].id}", saved.body)

    async def test_several_images_each_get_their_own_attachment(self):
        html = f'<p><img src="{PNG_DATA_URI}"></p><p><img src="{PNG_DATA_URI}"></p>'
        record = await self._record_with_html(html)
        saved = await get_model("CannedResponse").filter(id=record[0].id).first()
        self.assertNotIn("data:image/", saved.body)
        # Content-addressed storage may collapse identical bytes to one row; what matters is
        # that every occurrence in the HTML was rewritten.
        self.assertEqual(saved.body.count("/filestore/view/"), 2)

    async def test_text_without_an_inline_image_is_left_exactly_alone(self):
        html = "<p>Plain text with an <img src=\"/filestore/view/1\"> already attached.</p>"
        record = await self._record_with_html(html)
        saved = await get_model("CannedResponse").filter(id=record[0].id).first()
        self.assertEqual(saved.body, html)
        self.assertEqual(len(await self._attachments_for(record[0])), 0)

    async def test_a_corrupt_payload_is_left_inline_rather_than_stored(self):
        # A truncated paste should lose its image, not put a broken file in the filestore or
        # take the create down with it.
        html = '<p><img src="data:image/png;base64,!!!not-base64!!!"></p>'
        record = await self._record_with_html(html)
        self.assertEqual(len(await self._attachments_for(record[0])), 0)

    def test_the_guard_only_looks_at_strings(self):
        # It runs over every value of every created record, so a non-string must not raise.
        self.assertTrue(carries_inline_image("x data:image/png;base64,AA"))
        self.assertFalse(carries_inline_image("plain"))
        self.assertFalse(carries_inline_image(None))
        self.assertFalse(carries_inline_image(42))
        self.assertFalse(carries_inline_image({"a": 1}))


class TestInlineAttachmentsStayOutOfTheFilesPanel(TestCase):
    """An image inside the text is not a document filed against the record.

    Both arrive as attachments on the same record with no `field`, so before the `inline`
    marker the Files panel listed every picture dropped mid-sentence beside the contracts and
    invoices somebody had deliberately uploaded — and the more discoverable the editor's image
    button got, the worse that list became.
    """

    async def _record(self):
        return (await get_model("CannedResponse").create(shortcut="panel", body="<p>Body</p>"))[0]

    async def _panel(self, record):
        from fullfinity.modules.core.routes.attachment import record_files

        return await record_files("CannedResponse", record.id)

    async def _attach(self, record, *, inline):
        return await get_model("Attachment").create_from_file(
            file_content=PNG_DATA_URI.split(",", 1)[1],
            filename="shot.png",
            model="CannedResponse",
            record=record.id,
            field=None,
            inline=inline,
        )

    async def test_a_deliberately_uploaded_file_is_listed(self):
        record = await self._record()
        await self._attach(record, inline=False)
        self.assertEqual(len(await self._panel(record)), 1)

    async def test_an_image_embedded_in_the_content_is_not(self):
        record = await self._record()
        await self._attach(record, inline=True)
        self.assertEqual(
            await self._panel(record),
            [],
            "an image the reader can already see in the text is not a filed document",
        )

    async def test_the_two_are_separated_on_the_same_record(self):
        record = await self._record()
        filed = await self._attach(record, inline=False)
        await self._attach(record, inline=True)
        panel = await self._panel(record)
        self.assertEqual([entry["id"] for entry in panel], [filed])

    async def test_an_attachment_defaults_to_being_a_filed_document(self):
        # Every existing caller omits the flag, and none of them mean "inline".
        record = await self._record()
        attachment_id = await get_model("Attachment").create_from_file(
            file_content=PNG_DATA_URI.split(",", 1)[1],
            filename="shot.png",
            model="CannedResponse",
            record=record.id,
        )
        attachment = await get_model("Attachment").filter(id=attachment_id).first()
        self.assertFalse(attachment.inline)

    async def test_an_image_extracted_from_the_content_is_marked_inline(self):
        # The other producer: an image embedded before the record had an id, converted on save.
        created = await get_model("CannedResponse").create(
            shortcut="extracted", body=f'<p><img src="{PNG_DATA_URI}"></p>'
        )
        self.assertEqual(await self._panel(created[0]), [])
        attachments = await get_model("Attachment").filter(
            model="CannedResponse", record=created[0].id
        ).all()
        self.assertEqual(len(attachments), 1)
        self.assertTrue(attachments[0].inline)
