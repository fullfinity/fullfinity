# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from ..services.bill import read_bill


class BillImportWizard(Model):
    """Upload a supplier's bill and land on the draft it produced.

    Transient: the upload is a step, not a record. What's worth keeping afterwards is the
    draft and its `AiExtraction` row, both of which outlive this.
    """

    _transient = True
    _verbose_name = "Upload a Bill"

    upload_file = File(
        description="Bill",
        hint="A PDF or a photo of the supplier's invoice",
    )
    create_vendor = Boolean(
        default=True,
        description="Add the vendor if they are new",
        hint="Creates the supplier from the details printed on the bill — name, tax number "
             "and email — when no existing vendor matches. Turn this off to be asked instead.",
    )

    async def action_read(self):
        """Read the uploaded document into a Draft vendor bill and open it."""
        attachment = await self._store_upload()
        document = await read_bill(attachment, create_vendor=self.create_vendor)
        return await get_action(model="FinancialDocument", record_id=document.id)

    async def _store_upload(self):
        """The uploaded file as a real `Attachment`.

        It is kept rather than read and discarded: the draft has to be checkable against
        the document it came from, and a reviewer comparing a bill to a PDF they no longer
        have is just retyping it.
        """
        Attachment = get_model("Attachment")
        value = self.upload_file
        if not value or not isinstance(value, str):
            raise UserError(t("Choose a bill first."))

        # The client sends "filename;content_type;base64,<data>".
        parts = value.split(";")
        if len(parts) != 3 or "," not in parts[2]:
            raise UserError(t("That file could not be read. Try uploading it again."))

        filename, _content_type, payload = parts

        # `create_from_file` base64-decodes what it is given, so the encoded payload goes
        # through untouched — decoding it here would have it decoded twice. It answers
        # with the new id; extraction needs the record itself for checksum and mimetype.
        attachment_id = await Attachment.create_from_file(payload.split(",", 1)[1], filename)
        return await Attachment.filter(id=attachment_id).get()
