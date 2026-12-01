# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.exceptions import FullfinityError
from fullfinity.engine.logging import logger

from ..services.bill import read_bill
from fullfinity.enterprise.ai.services.client import is_enabled

# What a bill can arrive as. Anything else in the mail — a signature image, a terms
# PDF that isn't the invoice — rides along on the draft but is not read.
_READABLE_BILL_TYPES = ("application/pdf", "image/jpeg", "image/png", "image/webp")


class FinancialDocumentAi(Model):
    """The entry point for reading a bill: upload a document, land on the draft it made."""

    __inherit__ = "FinancialDocument"

    async def action_open_bill_import(cls):
        """Open the upload step. The reading happens when they press Create Draft Bill.

        Guarded here rather than by hiding the button: whether AI is on is per-company and
        lives on the Integration record, which view gating (evaluated against global
        Params) cannot read. So the button is always present and says plainly what to do,
        the way the other integrations behave.
        """
        if not await is_enabled():
            raise UserError(t(
                "AI is not switched on. An administrator can enable it under Integrations."
            ))
        return {
            "type": "wizard",
            "model": "BillImportWizard",
            "title": t("Upload a Bill"),
        }

    async def action_read_bill(cls, attachment_id: int):
        """Read an uploaded document into a Draft vendor bill and open it.

        Runs as the calling user like any other method — record rules apply to the
        supplier and product lookups, so the draft can only reference records that user
        could have picked by hand.
        """
        Attachment = get_model("Attachment")
        attachment = await Attachment.filter(id=attachment_id).get()

        document = await read_bill(attachment)
        return await get_action(model="FinancialDocument", record_id=document.id)

    async def create_from_email(cls, sender_email=None, subject=None, body=None,
                                attachments=None, route=None):
        """Read a forwarded supplier bill into a Draft. Called by `EmailRoute`.

        This is where bills actually come from: they arrive by email one at a time, all
        month, and the work is opening each one, saving the PDF and retyping it.
        Forwarding costs nothing per bill and doesn't care whether there are two a week
        or two hundred.

        The standard routing rule is wrong for this — it reads the SUBJECT and treats the
        SENDER as the party the record is about. A bill's meaning is in its attachment,
        and the sender is usually a colleague forwarding it, not the supplier being paid.

        Returns the created document, or None. None is a real answer: it leaves the email
        unread for a person to look at, which is what should happen to mail that carried
        nothing readable.
        """
        import base64
        import mimetypes

        Attachment = get_model("Attachment")

        for filename, content in attachments or []:
            if mimetypes.guess_type(filename)[0] not in _READABLE_BILL_TYPES:
                continue

            attachment_id = await Attachment.create_from_file(
                base64.b64encode(content).decode(), filename
            )
            attachment = await Attachment.filter(id=attachment_id).get()

            try:
                document = await read_bill(attachment)
            except FullfinityError as e:
                # An unreadable bill is not a fault in the mailbox — it is one document
                # that needs a person. `read_bill` has already recorded why on its
                # AiExtraction row.
                logger.info("Forwarded bill %r could not be read: %s", filename, e)
                return None

            # Everything else that came with it — a delivery note, a statement — rides
            # along on the draft, because the reviewer will want what the supplier sent.
            for other_name, other_content in attachments or []:
                if other_name != filename:
                    await Attachment.create_from_file(
                        base64.b64encode(other_content).decode(), other_name,
                        model="FinancialDocument", record=document.id,
                    )

            logger.info("Forwarded bill %r created Vendor Bill #%s", filename, document.id)
            return document

        return None
