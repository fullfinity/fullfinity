# SPDX-License-Identifier: Apache-2.0
"""
The record panels must answer in ONE request each — payload, badge and pictures together.

Opening a record used to fan out: the chatter thread, then a second call for the very
count of unread messages in that thread, then one call per distinct author picture to
turn an attachment id into a signed URL. Every one of those is a full round trip AFTER
the payload it belongs to has already arrived, which is invisible on a fast link and the
dominant cost on a real one.

So the contract these tests pin is about SHAPE, not speed:
  * `record-messages` carries `unread` — the Messages badge, from the request that loads
    the thread it counts.
  * `record-messages` and `document_followers` carry `image_url` — a ready-to-use signed
    URL, so nothing has to ask what an attachment id resolves to.

The URL half in particular has no visible symptom when it regresses: the client still
falls back to fetching each id, and the panel looks identical. It just costs a request per
face. (It also catches the plainer kind of mistake — the batch resolver reached the tree
once with a QuerySet left un-awaited, which no test then covered.)
"""

import base64

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# A 1x1 PNG — enough for a real Attachment row with a real checksum.
_PNG = base64.b64encode(
    bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753"
        "de0000000c4944415478da63f8ffff3f0005fe02fea6d0b6a40000000049454e44ae426082"
    )
).decode()


class TestRecordPanelPayloads(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        admin = await cls.ensure_admin_user()
        await admin.fetch_related("contact")
        cls.author = admin.contact

    async def _avatar_id(self, contact):
        """Give `contact` a real picture and return its attachment id."""
        attachment = await get_model("Attachment").create(
            name="avatar.png",
            base64=_PNG,
            mimetype="image/png",
            model="Contact",
            record=contact.id,
        )
        await contact.update(image=attachment[0].id)
        return attachment[0].id

    async def test_signed_urls_resolves_a_batch(self):
        """The resolver returns one signed URL per id, in a single query."""
        Contact = get_model("Contact")
        someone = await Contact.create(name="Batch Avatar Owner")
        image_id = await self._avatar_id(someone[0])

        urls = await get_model("Attachment").signed_urls([image_id, None, image_id], size=64)

        self.assertIn(image_id, urls, "the resolver must answer for the id it was given")
        url = urls[image_id]
        # Signed and sized: without `sig` the filestore refuses it, without `s` it serves
        # the source photograph into a 26px circle.
        self.assertIn("sig=", url, "a filestore URL must be signed")
        self.assertIn("s=64", url, "the requested rendition must be asked for")
        self.assertEqual(
            await get_model("Attachment").signed_urls([], size=64),
            {},
            "nothing to resolve must not hit the database",
        )

    async def test_record_messages_carry_unread_and_avatar_urls(self):
        from fullfinity.modules.core.routes.activity_stream import (
            ActivityStreamController,
            RecordMessagesPayload,
        )

        Contact = get_model("Contact")
        Message = get_model("Message")
        doc = await Contact.create(name="Panel Payload Doc")
        await self._avatar_id(self.author)

        await Message.create_message(
            body="hello",
            subject="",
            author=self.author,
            message_type="Message",
            model="Contact",
            document=doc[0].id,
            contacts=[],
            attachments=[],
        )

        ctrl = ActivityStreamController(request=None)
        result = await ctrl.get_record_messages(
            None, RecordMessagesPayload(model="Contact", document=doc[0].id)
        )

        self.assertIn(
            "unread",
            result,
            "the Messages badge rides with the thread it counts — a payload without it "
            "sends the form back for a second request, per record opened",
        )
        self.assertIsInstance(result["unread"], int)

        authored = [
            row for row in result["data"] if (row.get("author") or {}).get("image")
        ]
        self.assertTrue(authored, "expected the posted message back, with its author")
        for row in authored:
            self.assertTrue(
                row["author"].get("image_url"),
                "an author picture must arrive as a URL — an id costs one request per face",
            )
            self.assertIn("sig=", row["author"]["image_url"])

    async def test_document_followers_carry_avatar_urls(self):
        from fullfinity.modules.core.routes.message import MessageController

        Contact = get_model("Contact")
        doc = await Contact.create(name="Followed Doc")
        follower = await Contact.create(name="Follower With A Face")
        await self._avatar_id(follower[0])
        await doc[0].update(followers=[["link", [follower[0].id]]])

        ctrl = MessageController(request=None)
        rows = await ctrl.document_followers(
            None, {"model": "Contact", "document": doc[0].id}
        )

        matched = [r for r in rows if r["contact"]["id"] == follower[0].id]
        self.assertTrue(matched, "the linked follower must come back")
        self.assertTrue(
            matched[0]["contact"].get("image_url"),
            "a follower's picture must arrive as a URL — an id costs one request per face",
        )
        self.assertIn("sig=", matched[0]["contact"]["image_url"])

    # ------------------------------------------------------------------
    # The bundle: the same five payloads, one request.
    # ------------------------------------------------------------------

    async def _bundled_doc(self):
        """A Contact carrying a follower, an attachment, an activity and a message."""
        Contact = get_model("Contact")
        doc = (await Contact.create(name="Bundled Doc"))[0]
        follower = (await Contact.create(name="Bundle Follower"))[0]
        await doc.update(followers=[["link", [follower.id]]])
        await get_model("Attachment").create(
            name="spec.png",
            base64=_PNG,
            mimetype="image/png",
            model="Contact",
            record=doc.id,
        )
        await get_model("Message").create_message(
            body="bundled",
            subject="",
            author=self.author,
            message_type="Message",
            model="Contact",
            document=doc.id,
            contacts=[],
            attachments=[],
        )
        activity_type = await get_model("ActivityType").filter().first()
        if activity_type:
            await get_model("Activity").create(
                name="Call them back",
                activity_type=activity_type.id,
                model="Contact",
                record=doc.id,
                assigned_to=(await self.ensure_admin_user()).id,
            )
        return doc

    async def test_bundle_matches_the_endpoints_it_replaces(self):
        """Each slice is byte-for-byte what its own endpoint returns.

        This is the whole claim of the bundle: a TRANSPORT change, not a second contract.
        If a slice drifts, a client that moved onto the bundle silently starts parsing
        something the individual endpoint never sent.
        """
        from fullfinity.modules.core.routes.activity_stream import (
            ActivityStreamController,
            RecordMessagesPayload,
        )
        from fullfinity.modules.core.routes.attachment import AttachmentController
        from fullfinity.modules.core.routes.form_bundle import (
            FormBundleController,
            FormBundlePayload,
        )
        from fullfinity.modules.core.routes.message import MessageController

        doc = await self._bundled_doc()

        bundle = await FormBundleController(request=None).form_bundle(
            None, "Contact", doc.id, FormBundlePayload(fields=["name"])
        )

        self.assertNotIn(
            "errors",
            bundle,
            f"every panel must build for an ordinary record; got {bundle.get('errors')}",
        )
        for key in ("record", "files", "followers", "activities", "messages"):
            self.assertIn(key, bundle, f"the bundle must carry `{key}`")

        self.assertEqual(bundle["record"]["id"], doc.id)
        self.assertEqual(bundle["record"]["name"], "Bundled Doc")

        # Compare non-empty lists, or the equalities below hold trivially and this test
        # would keep passing against a bundle that had stopped building its panels.
        for key in ("files", "followers", "activities", "messages"):
            rows = bundle[key]["data"] if key == "messages" else bundle[key]
            self.assertTrue(
                rows,
                f"the fixture must give `{key}` something to carry — comparing two empty "
                f"lists proves nothing about whether the bundle builds this panel",
            )

        self.assertEqual(
            bundle["files"],
            await AttachmentController(request=None).get_files(None, "Contact", doc.id),
            "`files` must equal what GET /api/files/<model>/<id> returns",
        )
        self.assertEqual(
            bundle["followers"],
            await MessageController(request=None).document_followers(
                None, {"model": "Contact", "document": doc.id}
            ),
            "`followers` must equal what POST /api/document_followers returns",
        )
        self.assertEqual(
            bundle["messages"],
            await ActivityStreamController(request=None).get_record_messages(
                None, RecordMessagesPayload(model="Contact", document=doc.id)
            ),
            "`messages` must equal what POST /api/activity-stream/record-messages returns",
        )

    async def test_bundle_builds_only_the_parts_asked_for(self):
        """`parts` is the opt-in — a caller that wants two panels pays for two."""
        from fullfinity.modules.core.routes.form_bundle import (
            FormBundleController,
            FormBundlePayload,
        )

        doc = await self._bundled_doc()
        bundle = await FormBundleController(request=None).form_bundle(
            None,
            "Contact",
            doc.id,
            FormBundlePayload(parts=["record", "files"], fields=["name"]),
        )

        self.assertEqual(
            sorted(bundle.keys()),
            ["files", "record"],
            "a bundle must carry exactly the parts requested — building an unasked-for "
            "panel is the round trip this endpoint exists to remove, spent server-side",
        )

    async def test_bundle_rejects_an_unknown_part(self):
        """A typo'd part is an error, not a silently missing panel."""
        from fullfinity.engine.exceptions import ValidationError
        from fullfinity.modules.core.routes.form_bundle import (
            FormBundleController,
            FormBundlePayload,
        )

        doc = await self._bundled_doc()
        with self.assertRaises(ValidationError):
            await FormBundleController(request=None).form_bundle(
                None, "Contact", doc.id, FormBundlePayload(parts=["record", "flowers"])
            )
