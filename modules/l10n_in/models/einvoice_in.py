# SPDX-License-Identifier: Apache-2.0
"""Indian e-invoicing (IRN) and e-way bills BY FILE — without a connection to the government
systems. The invoice is exported as the JSON the portals' bulk upload takes; the user uploads
it, and brings the answer back: the IRN, acknowledgement and signed QR code from the
e-invoice portal (imported from its signed reply), and the e-way bill number (entered).

- IRN: NIC's INV-01 schema version 1.1 (einvoice1.gst.gov.in, "Bulk Generation"). Required
  from businesses with aggregate turnover above ₹5 crore (CGST Rules, rule 48(4)) for B2B,
  SEZ and export invoices and their credit notes; B2C is out of scope. The invoice must then
  print the QR code holding the IRN (rule 46(r)) — the portal's signed QR, as issued.
- E-way bill: the bulk-generation JSON of ewaybillgst.gov.in, for goods moved with a value
  over ₹50,000 (rule 138). The distance, mode and vehicle are the movement's, not the
  invoice's, so they are asked for when the file is made.
"""
import base64
import json

from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero, round_float

_REGISTERED = ("Registered Business", "Composition Dealer", "UIN Holder")


def _r(amount, step=0.01):
    return round_float(amount or 0.0, rounding=step)


def _pin(zip_code):
    digits = "".join(ch for ch in (zip_code or "") if ch.isdigit())
    return int(digits) if len(digits) == 6 else None


def _jwt_payload(token):
    """The claims of a JWT — read, not verified: the portal signed it, and we only need to know
    which invoice it answers."""
    part = (token or "").split(".")
    if len(part) < 2:
        return {}
    padded = part[1] + "=" * (-len(part[1]) % 4)
    return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))


class FinancialDocumentIndiaEinvoice(Model):
    __inherit__ = "FinancialDocument"

    in_irn = Char(
        max_length=64,
        description="IRN",
        readonly=True,
        clone=False,
        hint="The Invoice Reference Number the e-invoice portal issued, from its signed reply.",
    )
    in_irn_ack_no = Char(max_length=20, description="IRN Acknowledgement No.", readonly=True, clone=False)
    in_irn_ack_date = Char(
        max_length=19,
        description="IRN Acknowledgement Date",
        readonly=True,
        clone=False,
        hint="As the portal states it (IST).",
    )
    in_irn_signed_qr = Text(
        description="Signed QR Code",
        readonly=True,
        clone=False,
        hint="The QR code the portal signed for this invoice, printed on it as rule 46(r) requires.",
    )
    in_eway_bill_no = Char(max_length=12, description="E-Way Bill No.", readonly=True, clone=False)
    in_eway_bill_date = Date(description="E-Way Bill Date", readonly=True, clone=False)
    # Whether the issuing company is Indian — what shows the e-invoicing and e-way bill
    # controls, since this pack can be installed beside companies of other countries.
    in_gst_company = Boolean(
        description="Indian GST Company",
        calculate="compute_in_gst_company",
        store=False,
    )

    @Model.calculate("company", "company__country")
    async def compute_in_gst_company(self):
        india = await get_model("Country").filter(code="IND").first()
        for record in self:
            record.in_gst_company = bool(india and record.company and record.company.country_id == india.id)

    # -- IRN -------------------------------------------------------------------------------

    @Model.method
    async def action_download_irn_json(cls, records):
        """The selected invoices and credit notes as one file for the e-invoice portal's bulk
        upload — a JSON array of INV-01 documents."""
        payloads = [await record._in_irn_payload() for record in records]
        content = json.dumps(payloads, ensure_ascii=False, indent=1)
        name = records[0].number if len(records) == 1 else f"{len(records)}_documents"
        return {
            "type": "file_download",
            "filename": f"e-invoice_{(name or 'draft').replace('/', '-')}.json",
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "mimetype": "application/json",
        }

    async def _in_irn_supply_type(self, buyer, igst_charged):
        treatment = buyer.gst_treatment
        if treatment == "Overseas":
            return "EXPWP" if igst_charged else "EXPWOP"
        if treatment == "SEZ Unit or Developer":
            return "SEZWP" if igst_charged else "SEZWOP"
        if treatment == "Deemed Export":
            return "DEXP"
        if treatment in _REGISTERED and (buyer.tax_number or "").strip():
            return "B2B"
        raise UserError(t(
            "{number} is a sale to {buyer}, who has no GSTIN. E-invoicing covers sales to "
            "registered businesses, SEZ units and exports only.",
            number=self.number or "", buyer=buyer.display_name,
        ))

    async def _in_irn_payload(self):
        if self.state != "Posted" or self.type not in ("Customer Invoice", "Credit Note"):
            raise UserError(t("Only a posted customer invoice or credit note can be registered for an IRN."))
        await self.fetch_related(
            "company", "company__state", "contact", "contact__parent", "contact__country", "contact__state",
            "place_of_supply", "currency", "company__currency",
        )
        company, buyer = self.company, (self.contact.parent or self.contact)
        rate = self.exchange_rate or 1.0
        Tax = get_model("Tax")
        lines = await get_model("FinancialDocumentLine").filter(
            financial_document=self.id, display_type="Product",
        ).order_by("sequence ASC").prefetch_related(
            "product", "product__product", "uom", "taxes", "taxes__distribution_lines",
        ).all()
        items, totals = [], {"AssVal": 0.0, "CgstVal": 0.0, "SgstVal": 0.0, "IgstVal": 0.0, "TotInvVal": 0.0}
        for n, line in enumerate(lines, start=1):
            template = line.product.product if line.product_id else None
            hsn = ((template.hs_code if template else "") or "").strip()
            if not hsn:
                raise UserError(t("Add the HSN/SAC code to {product} before registering {number}.",
                                  product=line.description, number=self.number or ""))
            charged = [tax for tax in (line.taxes or []) if not tax.self_assessed]
            heads = {"IgstAmt": 0.0, "CgstAmt": 0.0, "SgstAmt": 0.0}
            for portion in await Tax.split_tax(charged, line.subtotal, line.total - line.subtotal):
                head = {"CGST": "CgstAmt", "SGST": "SgstAmt"}.get(portion["component"] or "", "IgstAmt")
                heads[head] += portion["amount"] * rate
            gross = line.quantity * line.unit_price * rate
            assessable = line.subtotal * rate
            item_total = assessable + sum(heads.values())
            service = hsn.startswith("99")
            item = {
                "SlNo": str(n),
                "PrdDesc": (line.description or "")[:300],
                "IsServc": "Y" if service else "N",
                "HsnCd": hsn,
                "Qty": _r(line.quantity, 0.001),
                "Unit": "OTH" if service or not line.uom else line.uom.gst_uqc_code(),
                "UnitPrice": _r(line.unit_price * rate, 0.001),
                "TotAmt": _r(gross),
                "Discount": _r(gross - assessable),
                "AssAmt": _r(assessable),
                "GstRt": sum(tax.rate for tax in charged if tax.vat_category in ("Standard Rate", "Zero Rated")),
                **{k: _r(v) for k, v in heads.items()},
                "TotItemVal": _r(item_total),
            }
            items.append(item)
            totals["AssVal"] += item["AssAmt"]
            totals["IgstVal"] += item["IgstAmt"]
            totals["CgstVal"] += item["CgstAmt"]
            totals["SgstVal"] += item["SgstAmt"]
            totals["TotInvVal"] += item["TotItemVal"]
        if not items:
            raise UserError(t("{number} has no lines to register.", number=self.number or ""))

        igst_charged = not is_zero(totals["IgstVal"], rounding=(company.currency.rounding if company.currency else None) or 0.01)
        supply = await self._in_irn_supply_type(buyer, igst_charged)
        abroad = supply.startswith("EXP")
        missing = []
        seller_pin, buyer_pin = _pin(company.zip), (999999 if abroad else _pin(buyer.zip))
        if not (company.tax_number or "").strip():
            missing.append(t("{company}'s GSTIN", company=company.display_name))
        if not (company.street and company.city and seller_pin and company.state and company.state.tax_code):
            missing.append(t("{company}'s address, city, state and 6-digit PIN code", company=company.display_name))
        if not abroad and not (buyer.street and buyer.city and buyer_pin and buyer.state and buyer.state.tax_code):
            missing.append(t("{buyer}'s address, city, state and 6-digit PIN code", buyer=buyer.display_name))
        if missing:
            raise UserError(t("Before registering {number}, add {missing}.",
                              number=self.number or "", missing=summarize_list(missing, limit=3, separator="; ")))

        country_name = buyer.country.name if buyer.country else ""
        pos = "96" if abroad else (self.place_of_supply.tax_code if self.place_of_supply else buyer.state.tax_code)
        total_inr = _r(self.total_amount * rate)
        values = {k: _r(v) for k, v in totals.items()}
        rounding = _r(total_inr - values["TotInvVal"])
        if abs(rounding) <= 99.99 and not is_zero(rounding, rounding=(company.currency.rounding if company.currency else None) or 0.01):
            values["RndOffAmt"] = rounding
            values["TotInvVal"] = total_inr
        if abroad and self.currency and self.currency.id != company.currency.id:
            values["TotInvValFc"] = _r(self.total_amount)
        reverse_charge = any(mention["treatment"] == "Reverse Charge" for mention in await self._in_mentions())
        payload = {
            "Version": "1.1",
            "TranDtls": {"TaxSch": "GST", "SupTyp": supply, "RegRev": "Y" if reverse_charge else "N", "IgstOnIntra": "N"},
            "DocDtls": {"Typ": "CRN" if self.type == "Credit Note" else "INV", "No": self.number,
                        "Dt": self.date.strftime("%d/%m/%Y")},
            "SellerDtls": {
                "Gstin": company.tax_number.strip().upper(), "LglNm": company.name[:100],
                "Addr1": company.street[:100], "Loc": company.city[:50], "Pin": seller_pin,
                "Stcd": company.state.tax_code,
            },
            "BuyerDtls": {
                "Gstin": "URP" if abroad else buyer.tax_number.strip().upper(), "LglNm": buyer.name[:100],
                "Pos": pos, "Addr1": (buyer.street or buyer.city or country_name or "NA")[:100],
                "Loc": (buyer.city or country_name or "NA")[:50], "Pin": buyer_pin,
                "Stcd": "96" if abroad else buyer.state.tax_code,
            },
            "ItemList": items,
            "ValDtls": values,
        }
        if company.street2:
            payload["SellerDtls"]["Addr2"] = company.street2[:100]
        if abroad and self.currency:
            payload["ExpDtls"] = {"ForCur": self.currency.name}
        return payload

    async def _in_mentions(self):
        await self.fetch_related("lines", "lines__taxes")
        return self.tax_mentions()

    # -- e-way bill ------------------------------------------------------------------------

    async def action_in_eway_bill(self):
        """Open the e-way bill form for this invoice: the movement's details, the file for the
        portal, and the number the portal gives back."""
        return await get_action(
            identifier="india_eway_bill_wizard_action", ctx={"default_document": self.id},
        )


class IndiaIrnImportWizard(Model):
    """Bring the e-invoice portal's answer back: its signed reply for one invoice or many
    (the JSON it returns, one object or a list), matched to the invoices by the document
    number and type inside the signed invoice, for this company's GSTIN."""

    _verbose_name = "Import IRN Reply"
    _transient = True

    company = ManyToOne(
        "Company",
        related_name="india_irn_import_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    reply_file = File(
        description="Portal Reply",
        hint="The JSON the e-invoice portal returned for the invoices you uploaded.",
    )

    @Model.client_callable
    async def action_import_irn_reply(self):
        replies = self._in_read_reply()
        await self.fetch_related("company")
        gstin = (self.company.tax_number or "").strip().upper()
        Document = get_model("FinancialDocument")
        updated, unmatched = 0, []
        for reply in replies:
            claims = _jwt_payload(reply.get("SignedInvoice"))
            data = claims.get("data")
            invoice = json.loads(data) if isinstance(data, str) else (data or {})
            details = invoice.get("DocDtls") or {}
            seller = ((invoice.get("SellerDtls") or {}).get("Gstin") or "").upper()
            number = details.get("No")
            kind = "Credit Note" if details.get("Typ") == "CRN" else "Customer Invoice"
            document = None
            if number and seller == gstin:
                document = await Document.filter(
                    company=self.company.id, number=number, type=kind, state="Posted",
                ).first()
            if document is None or not reply.get("Irn"):
                unmatched.append(number or reply.get("Irn") or "?")
                continue
            # The portal's answer, recorded on a posted invoice the user cannot edit.
            with elevate():
                await document.update(
                    in_irn=reply["Irn"], in_irn_ack_no=str(reply.get("AckNo") or ""),
                    in_irn_ack_date=str(reply.get("AckDt") or ""), in_irn_signed_qr=reply.get("SignedQRCode") or "",
                )
            updated += 1
        message = t_plural("Recorded the IRN of {count} document.", "Recorded the IRN of {count} documents.", count=updated)
        if unmatched:
            message += " " + t_plural(
                "No posted invoice of this company matched {count} reply: {numbers}.",
                "No posted invoice of this company matched {count} replies: {numbers}.",
                count=len(unmatched), numbers=summarize_list(unmatched),
            )
        return {"type": "notify", "message": message, "color": "orange" if unmatched else "green"}

    def _in_read_reply(self):
        value = self.reply_file
        if not value or not isinstance(value, str) or "," not in value:
            raise UserError(t("Upload the portal's reply first."))
        try:
            content = base64.b64decode(value.split(",", 1)[1]).decode("utf-8-sig")
            parsed = json.loads(content)
        except (ValueError, UnicodeDecodeError) as exc:
            raise UserError(t("The file is not the JSON the e-invoice portal returns.")) from exc
        if isinstance(parsed, dict):
            parsed = parsed.get("Data") if isinstance(parsed.get("Data"), list) else [parsed.get("Data") or parsed]
        replies = [reply for reply in parsed if isinstance(reply, dict)]
        if not replies:
            raise UserError(t("The file is not the JSON the e-invoice portal returns."))
        return replies


class IndiaEwayBillWizard(Model):
    """The e-way bill for one invoice of goods: the movement's details, the file the e-way bill
    portal's bulk generation takes, and the number it gives back."""

    _verbose_name = "E-Way Bill"
    _transient = True

    document = ManyToOne(
        "FinancialDocument", related_name="india_eway_bill_wizards", description="Invoice",
        required=True, on_delete="CASCADE",
    )
    distance_km = Integer(
        description="Distance (km)",
        hint="How far the goods travel within India, up to 4,000 km — to the port for an export.",
    )
    transport_mode = Selection(choices=["Road", "Rail", "Air", "Ship"], default="Road", description="Transport Mode")
    vehicle_number = Char(max_length=20, description="Vehicle No.", hint="For goods moved by road, e.g. KA12AB1234.")
    vehicle_type = Selection(choices=["Regular", "Over Dimensional Cargo"], default="Regular", description="Vehicle Type")
    transporter_id = Char(max_length=15, description="Transporter ID", hint="The transporter's GSTIN or enrolment ID.")
    transporter_name = Char(max_length=100, description="Transporter")
    transport_doc_no = Char(max_length=15, description="Transport Document No.", hint="The railway receipt, airway bill or bill of lading.")
    transport_doc_date = Date(description="Transport Document Date")
    eway_bill_no = Char(max_length=12, description="E-Way Bill No.", hint="The 12-digit number the portal issued.")
    eway_bill_date = Date(description="E-Way Bill Date")

    @Model.client_callable
    async def action_download_eway_json(self):
        payload = await self._in_eway_payload()
        content = json.dumps(payload, ensure_ascii=False, indent=1)
        return {
            "type": "file_download",
            "filename": f"e-way-bill_{(self.document.number or '').replace('/', '-')}.json",
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "mimetype": "application/json",
        }

    @Model.client_callable
    async def action_record_eway_bill(self):
        digits = "".join(ch for ch in (self.eway_bill_no or "") if ch.isdigit())
        if len(digits) != 12:
            raise UserError(t("An e-way bill number has 12 digits."))
        await self.fetch_related("document")
        with elevate():
            await self.document.update(in_eway_bill_no=digits, in_eway_bill_date=self.eway_bill_date or await company_today(self.document.company_id))
        return {"type": "notify", "message": t("E-way bill {number} recorded.", number=digits), "color": "green"}

    async def _in_eway_payload(self):
        await self.fetch_related(
            "document", "document__company", "document__company__state", "document__contact",
            "document__contact__parent", "document__contact__state", "document__company__currency",
        )
        document = self.document
        if document.state != "Posted" or document.type != "Customer Invoice":
            raise UserError(t("An e-way bill file is made from a posted customer invoice."))
        if not self.distance_km or not 0 < self.distance_km <= 4000:
            raise UserError(t("Enter the distance the goods travel within India, up to 4,000 km."))
        mode = {"Road": 1, "Rail": 2, "Air": 3, "Ship": 4}[self.transport_mode or "Road"]
        if mode == 1 and not ((self.vehicle_number or "").strip() or (self.transporter_id or "").strip()):
            raise UserError(t("Goods moved by road need the vehicle number or the transporter ID."))
        if mode != 1 and not (self.transport_doc_no or "").strip():
            raise UserError(t("Goods moved by rail, air or ship need the transport document number."))
        company, buyer = document.company, (document.contact.parent or document.contact)
        abroad = buyer.gst_treatment == "Overseas"
        registered = buyer.gst_treatment in _REGISTERED + ("SEZ Unit or Developer", "Deemed Export") and (buyer.tax_number or "").strip()
        rate = document.exchange_rate or 1.0
        Tax = get_model("Tax")
        lines = await get_model("FinancialDocumentLine").filter(
            financial_document=document.id, display_type="Product",
        ).order_by("sequence ASC").prefetch_related("product", "product__product", "uom", "taxes", "taxes__distribution_lines").all()
        items, values = [], {"totalValue": 0.0, "cgstValue": 0.0, "sgstValue": 0.0, "igstValue": 0.0, "cessValue": 0.0}
        taxed = False
        for n, line in enumerate(lines, start=1):
            template = line.product.product if line.product_id else None
            hsn = ((template.hs_code if template else "") or "").strip()
            if not hsn or hsn.startswith("99"):
                continue  # services move no goods
            charged = [tax for tax in (line.taxes or []) if not tax.self_assessed]
            rates = {"igstRate": 0.0, "cgstRate": 0.0, "sgstRate": 0.0}
            for tax in charged:
                for portion in tax.distribution_lines or []:
                    key = {"CGST": "cgstRate", "SGST": "sgstRate"}.get(portion.tax_component or "", "igstRate")
                    rates[key] += tax.rate * portion.percentage / 100.0
            for portion in await Tax.split_tax(charged, line.subtotal, line.total - line.subtotal):
                key = {"CGST": "cgstValue", "SGST": "sgstValue"}.get(portion["component"] or "", "igstValue")
                values[key] += portion["amount"] * rate
            taxed = taxed or any(rates.values())
            values["totalValue"] += line.subtotal * rate
            items.append({
                "itemNo": len(items) + 1, "productName": (template.name or "")[:100], "productDesc": (line.description or "")[:100],
                "hsnCode": int(hsn) if hsn.isdigit() else hsn, "quantity": _r(line.quantity, 0.001),
                "qtyUnit": line.uom.gst_uqc_code() if line.uom else "OTH", "taxableAmount": _r(line.subtotal * rate),
                **{k: _r(v) for k, v in rates.items()}, "cessRate": 0,
            })
        if not items:
            raise UserError(t("{number} moves no goods: an e-way bill is for goods only.", number=document.number or ""))
        from_pin, to_pin = _pin(company.zip), _pin(buyer.zip)
        if not (from_pin and company.state and company.state.tax_code):
            raise UserError(t("Add {company}'s state and 6-digit PIN code first.", company=company.display_name))
        if not abroad and not (to_pin and buyer.state and buyer.state.tax_code):
            raise UserError(t("Add {buyer}'s state and 6-digit PIN code first.", buyer=buyer.display_name))
        to_state = 99 if abroad else int(buyer.state.tax_code)
        bill = {
            "userGstin": company.tax_number.strip().upper(),
            "supplyType": "O",
            "subSupplyType": 3 if abroad else 1,
            "docType": "INV" if taxed or abroad else "BIL",
            "docNo": document.number,
            "docDate": document.date.strftime("%d/%m/%Y"),
            "transType": 1,
            "fromGstin": company.tax_number.strip().upper(),
            "fromTrdName": company.name[:100],
            "fromAddr1": (company.street or "")[:120],
            "fromPlace": (company.city or "")[:50],
            "fromPincode": from_pin,
            "fromStateCode": int(company.state.tax_code),
            "actualFromStateCode": int(company.state.tax_code),
            "toGstin": buyer.tax_number.strip().upper() if registered else "URP",
            "toTrdName": buyer.name[:100],
            "toAddr1": (buyer.street or "")[:120],
            "toPlace": (buyer.city or "")[:50],
            "toPincode": 999999 if abroad else to_pin,
            "toStateCode": to_state,
            "actualToStateCode": to_state,
            **{k: _r(v) for k, v in values.items()},
            "totInvValue": _r(document.total_amount * rate),
            "transMode": mode,
            "transDistance": self.distance_km,
            "transporterId": (self.transporter_id or "").strip().upper(),
            "transporterName": (self.transporter_name or "").strip(),
            "mainHsnCode": items[0]["hsnCode"],
            "itemList": items,
        }
        if mode == 1:
            bill["vehicleNo"] = (self.vehicle_number or "").replace(" ", "").upper()
            bill["vehicleType"] = "O" if self.vehicle_type == "Over Dimensional Cargo" else "R"
        else:
            bill["transDocNo"] = self.transport_doc_no.strip()
            bill["transDocDate"] = (self.transport_doc_date or document.date).strftime("%d/%m/%Y")
        return {"version": "1.0.0621", "billLists": [bill]}
