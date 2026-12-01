# SPDX-License-Identifier: Apache-2.0
from fastapi import HTTPException, UploadFile, Request
from fastapi.responses import JSONResponse
from fullfinity.modules.core.routes.attachment import process_file

from typing import List, Dict, Any
from fullfinity.engine.base import *


ROUTER_PREFIX = "/api"


##########################
#############POST MESSAGE
##########################


async def record_followers_payload(model: str, document) -> List[Dict[str, Any]]:
    """A record's followers as `[{id, contact: {id, name, email, image, image_url, user}}]`.

    Module-level so the form-bundle endpoint composes the same list into its one payload
    without a second round trip — and without a second copy of this query.
    """
    if not model or not document:
        return []
    contacts = await get_model("Message").record_followers(model, int(document))
    User = get_model("User")
    # Resolve every follower's linked user in ONE query, not one per follower.
    contact_ids = [c.id for c in contacts]
    user_by_contact: Dict[int, int] = {}
    if contact_ids:
        # id + contact only — User carries heavy calculated fields (permissions/registry)
        # that full hydration would compute here for a payload that needs neither.
        for u in await User.filter(contact__in=contact_ids).with_fields("id", "contact").all():
            user_by_contact.setdefault(u.contact_id, u.id)
    # Avatars as ready-to-use URLs (26px slot → the 64px rendition at 2x). A filestore
    # URL is signed, so sending the attachment id instead meant the panel asked for one
    # URL per follower, each a round trip after this payload had already landed.
    Attachment = get_model("Attachment")
    urls = await Attachment.signed_urls([c.image for c in contacts], size=64)
    result = []
    for c in contacts:
        image_id = Attachment.attachment_id(c.image)
        result.append({
            "id": c.id,
            "contact": {
                "id": c.id,
                "name": c.name,
                "email": c.email,
                "image": c.image,
                "image_url": urls.get(image_id) if image_id else None,
                "user": user_by_contact.get(c.id),
            },
        })
    return result


async def upload_files_to_post_files(model_name: str, record_id: int, files: List[UploadFile]):
    attachment_ids = []
    for file in files:
        attachment = await process_file(file["content"], file["filename"], model_name, record_id, None)
        attachment_ids.append(attachment.id)
    return attachment_ids


class MessageController(Controller):
    _name = "message"

    @route("/api/send_message", methods=["PUT"], auth="internal")
    async def send_message(self, request: Request, request_body: Dict[str, Any]):
        contacts = request_body.get("contacts", [])
        subject = request_body.get("subject", "")

        # Support both new format (message_type) and old format (type+subtype) for backwards compat
        if "message_type" in request_body:
            message_type = request_body.get("message_type", "Message")
        else:
            # Map old format: subtype "Note" -> "Note", otherwise "Message"
            old_subtype = request_body.get("subtype", "Discussion")
            message_type = "Note" if old_subtype == "Note" else "Message"

        body = request_body.get("body", "")
        attachments = request_body.get("attachments", [])
        model = request_body.get("model")
        document = request_body.get("document")
        send_immediately = request_body.get("send_immediately", False)

        # Fetch author
        env = env_ctx.get()
        author_id = env.user.id if env.user else env.user_id
        user = await get_model("User").filter(id=author_id).prefetch_related("contact").first()
        author = user.contact if user else None

        # A reply is written in kind with what it answers (see Message.reply) — the caller
        # does not choose note or message for it. Loaded through the ORM, so the reader's own
        # access decides what can be answered, and it must be on the record named.
        reply_to = request_body.get("reply_to")
        if reply_to:
            original = await get_model("Message").filter(
                id=int(reply_to), model=model, document=int(document or 0)
            ).first()
            if not original:
                raise MissingError(t("That message no longer exists."))
            await original.reply(body, author, attachments=attachments)
            return JSONResponse(status_code=201, content={"message": "Message sent successfully"})

        # Call the create_message method
        await get_model("Message").create_message(
            body=body,
            subject=subject,
            author=author,
            message_type=message_type,
            model=model,
            document=document,
            contacts=contacts,
            attachments=attachments,
            # A Message normally emails the recipients; callers can opt out (e.g. a live-chat
            # reply, which the visitor reads by polling — no email, no recipients required).
            send=request_body.get("send", message_type == "Message"),
            send_immediately=send_immediately,
            # Sent from a document template (the Send button on a quote or invoice) it is the
            # business's document and goes out branded; typed by hand it is a person writing,
            # and goes out the way a person's email looks. The template only chooses how the
            # sender's OWN email is dressed, so the client's word on it is enough.
            layout="Branded" if request_body.get("template") else "Personal",
        )

        return JSONResponse(status_code=201, content={"message": "Message sent successfully"})

    @route("/api/message/pin", methods=["POST"], auth="internal")
    async def pin_message(self, request: Request, request_body: Dict[str, Any]):
        """Pin/unpin one internal note on a record's thread — `{message_id, pinned}`.

        The message is loaded through the ORM, so the reader's own access decides what
        can be pinned: the chatter record rule scopes a Message to documents the user
        may read. Whether it may be pinned *at all* is `Message.set_pinned`'s call.
        """
        message_id = int(request_body.get("message_id") or 0)
        message = await get_model("Message").filter(id=message_id).first()
        if not message:
            raise MissingError(t("That message no longer exists."))
        pinned = await message.set_pinned(bool(request_body.get("pinned", True)))
        return JSONResponse(status_code=200, content={"id": message_id, "pinned": pinned})

    @route("/api/fetch_user_messages/{user_id}", methods=["GET"], auth="internal")
    async def fetch_user_messages(self, request: Request, user_id: int):
        """
        Fetch messages where the user's contact matches any contact in the message's contacts field.
        """
        # Step 1: Find the user's contact from the User model
        User = get_model("User")
        user = await User.filter(id=user_id).prefetch_related("contact").first()
        if not user or not user.contact:
            raise HTTPException(status_code=404, detail="Contact not found for this user")
        user_contact = user.contact

        # Step 2: Find all messages where the user's contact is in the contacts M2M field
        Message = get_model("Message")
        messages = await Message.filter(contacts__in=[user_contact]).prefetch_related("contacts").all()

        # Step 3: Serialize the data
        serialized_data = [serialize(message) for message in messages]

        return serialized_data

    @route("/api/manage_followers", methods=["PUT"], auth="internal")
    async def document_follower_update(self, request: Request, request_body: Dict[str, Any]):
        with elevate():
            follow = request_body.get("follow", False)
            user_id = request_body.get("user_id", False)
            contacts = request_body.get("contacts", [])
            document = request_body.get("document", 0)
            model = request_body.get("model", "")
            toggle = request_body.get("toggle", "")

            record = await get_model(model).filter(id=int(document)).first() if model and document else None
            if not record or "followers" not in type(record)._fields:
                return JSONResponse(status_code=404, content={"message": "Record has no followers relation"})

            async def manage_follower(contact_id: int, follow: bool):
                # Add/remove a follower via the record's navigable `followers` M2M(Contact).
                contact = await get_model("Contact").filter(id=contact_id).first()
                if not contact:
                    return ValueError("Contact was not found")
                await record.fetch_related("followers")
                current = {c.id for c in (record.followers or [])}
                if follow and contact_id not in current:
                    await record.update(followers=[["link", contact_id]])
                elif not follow and contact_id in current:
                    await record.update(followers=[["unlink", contact_id]])

            if user_id:
                user = await get_model("User").filter(id=int(user_id)).prefetch_related("contact").first()
                contact = user.contact if user else None

                if contact:
                    await manage_follower(contact.id, follow)
                else:
                    return ValueError("Contact was not found")
            else:
                for contact_id in contacts:
                    response = await manage_follower(int(contact_id), follow)
                    if isinstance(response, JSONResponse):
                        return response

            # (Everyone viewing the record is told the audience changed by the `followers`
            # write itself — see Model.update — so this route adds nothing.)
            return JSONResponse(status_code=200, content={"message": "Followers updated successfully"})

    @route("/api/record_notification", methods=["POST"], auth="internal")
    async def record_notification(self, request: Request, request_body: Dict[str, Any]):
        """The signed-in user's "notify me about this record" setting:
        `{preference, default, overridden}`."""
        return await get_model("NotificationPreference").for_record(
            request_body.get("model"), request_body.get("document")
        )

    @route("/api/record_notification", methods=["PUT"], auth="internal")
    async def set_record_notification(self, request: Request, request_body: Dict[str, Any]):
        """Set it. Always for the signed-in user — the payload names no user."""
        return await get_model("NotificationPreference").set_for_record(
            request_body.get("model"), request_body.get("document"), request_body.get("preference")
        )

    @route("/api/document_followers", methods=["POST"], auth="internal")
    async def document_followers(self, request: Request, request_body: Dict[str, Any]):
        """A record's followers as `[{id, contact: {id, name, email, image, user}}]` — the
        collaboration followers panel / recipient list. `contact.user` is the follower's linked
        user id (or null), used to tell whether the current user is following. Reads the
        record's navigable `followers` M2M via `Message.record_followers`."""
        return await record_followers_payload(
            request_body.get("model"), request_body.get("document")
        )
