# SPDX-License-Identifier: Apache-2.0
"""Saving a File field with the bytes it already holds changes nothing.

It used to delete the attachment and write an identical one. Every module install
re-registers each integration's logo and each theme's thumbnail, so an install rewrote over a
thousand attachments and queued as many reclaim entries — all still in use — which pushed real
orphans past the sweep's batch.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k FileFieldSameBytes
"""
import base64

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase

_PIXEL = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
_OTHER = base64.b64encode(base64.b64decode(_PIXEL) + b"\0").decode()


class TestFileFieldSameBytes(TestCase):
    async def _image_attachment(self, user):
        return await get_model("Attachment").filter(model="User", record=user.id, field="image").first()

    async def test_the_same_file_keeps_its_attachment_and_queues_nothing(self):
        Reclaim = get_model("FilestoreReclaim")
        with elevate():
            user = (await get_model("User").create(name="Same Bytes", email="same@example.com"))[0]
            await user.update(image=f"face.png;data:image/png;base64,{_PIXEL}")
            first = await self._image_attachment(user)
            queued = await Reclaim.filter().count()

            await user.update(image=f"face.png;data:image/png;base64,{_PIXEL}")
            again = await self._image_attachment(user)

        self.assertEqual(again.id, first.id, "an identical re-save replaced the attachment")
        self.assertEqual(await Reclaim.filter().count(), queued, "an identical re-save queued a reclaim")

    async def test_different_bytes_still_replace_it(self):
        with elevate():
            user = (await get_model("User").create(name="New Bytes", email="new@example.com"))[0]
            await user.update(image=f"face.png;data:image/png;base64,{_PIXEL}")
            first = await self._image_attachment(user)
            await user.update(image=f"face.png;data:image/png;base64,{_OTHER}")
            second = await self._image_attachment(user)
        self.assertNotEqual(second.id, first.id)
        self.assertNotEqual(second.checksum, first.checksum)
