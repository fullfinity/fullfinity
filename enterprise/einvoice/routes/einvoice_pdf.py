# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fastapi import Request
from fastapi.responses import Response

from fullfinity.engine.base import *


class EInvoicePdfController(Controller):
    _name = "einvoice_pdf"

    @route("/einvoice/pdf/{doc_id}", methods=["GET"], auth="internal")
    async def einvoice_pdf(self, request: Request, doc_id: int):
        """The hybrid e-invoice PDF (Factur-X / ZUGFeRD): the invoice PDF as PDF/A-3 with the
        e-invoice XML embedded."""
        doc = await get_model("FinancialDocument").filter(id=doc_id).first()
        if not doc:
            raise MissingError(t("Invoice not found."))
        pdf = await doc._einvoice_hybrid_pdf()
        if pdf is None:
            raise UserError(t("This document's e-invoice profile is not delivered as a PDF."))
        name = f"einvoice-{doc.number or doc.id}.pdf"
        return Response(
            content=pdf,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{name}"'},
        )
