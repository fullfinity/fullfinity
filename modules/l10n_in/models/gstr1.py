# SPDX-License-Identifier: Apache-2.0
import base64
import json
from datetime import timedelta

from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero, round_float

# Treatments whose holder files GSTR-1 under a GSTIN (B2B); everyone else is B2C or export.
_REGISTERED = ("Registered Business", "Composition Dealer", "SEZ Unit or Developer", "Deemed Export", "UIN Holder")
# An inter-State invoice to an unregistered buyer above this value is listed one by one
# (B2CL); below it, summed by place of supply and rate (B2CS). ₹1 lakh from the August 2024
# period (₹2.5 lakh before).
_B2CL_ABOVE = 100000.0
# The shipped nil-rated tax: nil and exempt supplies are reported in separate columns, and a
# zero rate does not tell them apart.
_NIL_RATED = "india_gst_nil"


async def _month_start():
    first = (await company_today()).replace(day=1)
    return (first - timedelta(days=1)).replace(day=1)


async def _month_end():
    return (await company_today()).replace(day=1) - timedelta(days=1)


def _r(amount):
    return round_float(amount or 0.0, rounding=0.01)


class IndiaGstr1Wizard(Model):
    """GSTR-1, the statement of outward supplies, as the JSON file the GST portal takes
    (Returns → GSTR-1 → Prepare Offline → Upload) — GSTN's GSTR-1 schema (Save GSTR-1 v5.0),
    the format its offline tool writes.

    Read from what was posted: each customer invoice and credit note of the month, its tax
    lines (the rate, and the head from the line's component — CGST, SGST, else integrated)
    and its document lines (HSN, quantity and unit for the HSN summary). A document goes to
    the section its buyer's GST treatment and place of supply decide: B2B and CDNR for a
    registered buyer (SEZ and deemed exports by their invoice type), B2CL and CDNUR for a
    large inter-State sale to an unregistered one, B2CS summed for the rest, EXP for a
    buyer abroad. Nil-rated, exempt and non-GST supplies go to NIL; every line to HSN; the
    series used to DOC_ISSUE. Amounts are in rupees, as filed.
    """

    _verbose_name = "GSTR-1"
    _transient = True

    date_from = Date(description="From Date", required=True, default=lambda self: _month_start())
    date_to = Date(description="To Date", required=True, default=lambda self: _month_end())
    company = ManyToOne(
        "Company",
        related_name="india_gstr1_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
    async def action_download_gstr1(self):
        payload = await self.gstr1_payload()
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return {
            "type": "file_download",
            "filename": f"GSTR1_{payload['gstin']}_{payload['fp']}.json",
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "mimetype": "application/json",
        }

    async def gstr1_payload(self) -> dict:
        await self.fetch_related("company", "company__state", "company__currency")
        company = self.company
        gstin = (company.tax_number or "").strip().upper()
        if not gstin:
            raise UserError(t("Add {company}'s GSTIN to its Tax ID before preparing GSTR-1.", company=company.display_name))
        documents = await get_model("FinancialDocument").filter(
            Q(company=company.id) & Q(state="Posted") & Q(type__in=["Customer Invoice", "Credit Note"])
            & Q(date__gte=self.date_from) & Q(date__lte=self.date_to) & Q(entry__isnull=False)
        ).order_by("date ASC", "number ASC").prefetch_related(
            "contact", "contact__parent", "contact__country", "place_of_supply", "journal",
        ).all()

        tax_lines = {}
        if documents:
            for line in await get_model("JournalEntryLine").filter(
                Q(entry__in=[d.entry_id for d in documents]) & Q(tax__isnull=False)
            ).prefetch_related("tax").all():
                tax_lines.setdefault(line.entry_id, []).append(line)

        sections = {"b2b": {}, "b2cl": {}, "b2cs": {}, "cdnr": {}, "cdnur": [], "exp": {}, "nil": {}}
        registered_docs = set()
        for document in documents:
            await self._gstr1_place(document, tax_lines.get(document.entry_id, []), sections, registered_docs)

        payload = {"gstin": gstin, "fp": self.date_to.strftime("%m%Y")}
        if sections["b2b"]:
            payload["b2b"] = [{"ctin": ctin, "inv": invoices} for ctin, invoices in sections["b2b"].items()]
        if sections["b2cl"]:
            payload["b2cl"] = [{"pos": pos, "inv": invoices} for pos, invoices in sections["b2cl"].items()]
        if sections["b2cs"]:
            payload["b2cs"] = [
                {"sply_ty": sply, "pos": pos, "typ": "OE", "rt": rate, **{k: _r(v) for k, v in amounts.items()}}
                for (sply, pos, rate), amounts in sections["b2cs"].items()
            ]
        if sections["cdnr"]:
            payload["cdnr"] = [{"ctin": ctin, "nt": notes} for ctin, notes in sections["cdnr"].items()]
        if sections["cdnur"]:
            payload["cdnur"] = sections["cdnur"]
        if sections["exp"]:
            payload["exp"] = [{"exp_typ": kind, "inv": invoices} for kind, invoices in sections["exp"].items()]
        if sections["nil"]:
            payload["nil"] = {"inv": [
                {"sply_ty": sply, **{k: _r(v) for k, v in amounts.items()}} for sply, amounts in sections["nil"].items()
            ]}
        hsn = await self._gstr1_hsn(documents, registered_docs)
        if hsn:
            payload["hsn"] = hsn
        doc_issue = await self._gstr1_doc_issue()
        if doc_issue:
            payload["doc_issue"] = {"doc_det_new": doc_issue}
        return payload

    async def _gstr1_place(self, document, lines, sections, registered_docs):
        """File one document in the section its buyer and place of supply decide."""
        company = self.company
        buyer = document.contact.parent or document.contact
        treatment = buyer.gst_treatment
        abroad = treatment == "Overseas"
        registered = treatment in _REGISTERED and bool((buyer.tax_number or "").strip())
        if registered:
            registered_docs.add(document.id)
        origin = (document.journal.establishment_state_id if document.journal else None) or company.state_id
        state = document.place_of_supply
        pos = "96" if abroad else (state.tax_code if state is not None else "")
        inter = abroad or (document.place_of_supply_id != origin)
        note = document.type == "Credit Note"
        sign = -1.0 if note else 1.0
        rate = document.exchange_rate or 1.0
        value = _r(abs(document.total_amount * rate))

        rows, nil, reverse_charge = {}, {}, False
        for line in lines:
            tax = line.tax
            base = line.tax_base * sign
            if tax.vat_category in ("Exempt", "Outside Scope"):
                column = "ngsup_amt" if tax.vat_category == "Outside Scope" else (
                    "nil_amt" if tax.identifier == _NIL_RATED else "expt_amt")
                nil[column] = nil.get(column, 0.0) + base
                continue
            if tax.vat_category == "Reverse Charge":
                reverse_charge = True
            row = rows.setdefault(tax.rate, {"txval": 0.0, "iamt": 0.0, "camt": 0.0, "samt": 0.0})
            row["txval"] += base
            amount = (line.credit - line.debit) * sign
            head = {"CGST": "camt", "SGST": "samt"}.get(line.tax_component or "", "iamt")
            row[head] += amount

        if nil and not abroad:
            sply = ("INTR" if inter else "INTRA") + ("B2B" if registered else "B2C")
            bucket = sections["nil"].setdefault(sply, {"nil_amt": 0.0, "expt_amt": 0.0, "ngsup_amt": 0.0})
            for column, amount in nil.items():
                bucket[column] += amount * sign  # a credit note takes its value back off
        if not rows:
            return

        def items(numbered=True, heads=("iamt",) if inter else ("camt", "samt")):
            out = []
            for n, (rt, row) in enumerate(sorted(rows.items()), start=1):
                detail = {"rt": rt, "txval": _r(row["txval"]), **{h: _r(row[h]) for h in heads}, "csamt": 0}
                out.append({"num": n, "itm_det": detail} if numbered else detail)
            return out

        number, when = document.number, document.date.strftime("%d-%m-%Y")
        charged_igst = any(not is_zero(row["iamt"], rounding=(company.currency.rounding if company.currency else None) or 0.01) for row in rows.values())
        if abroad:
            kind = "WPAY" if charged_igst else "WOPAY"
            if note:
                sections["cdnur"].append({
                    "typ": "EXP" + ("WP" if charged_igst else "WOP"), "ntty": "C", "nt_num": number, "nt_dt": when,
                    "val": value, "itms": items(),
                })
            else:
                sections["exp"].setdefault(kind, []).append({
                    "inum": number, "idt": when, "val": value, "itms": items(numbered=False),
                })
            return
        if registered:
            inv_typ = {"SEZ Unit or Developer": "SEWP" if charged_igst else "SEWOP", "Deemed Export": "DE"}.get(treatment, "R")
            entry = {"val": value, "pos": pos, "rchrg": "Y" if reverse_charge else "N", "inv_typ": inv_typ, "itms": items()}
            ctin = buyer.tax_number.strip().upper()
            if note:
                sections["cdnr"].setdefault(ctin, []).append({"ntty": "C", "nt_num": number, "nt_dt": when, **entry})
            else:
                sections["b2b"].setdefault(ctin, []).append({"inum": number, "idt": when, **entry})
            return
        large = inter and await self._gstr1_invoice_value(document, value) > _B2CL_ABOVE
        if large:
            if note:
                sections["cdnur"].append({
                    "typ": "B2CL", "ntty": "C", "nt_num": number, "nt_dt": when, "val": value, "pos": pos,
                    "itms": items(),
                })
            else:
                sections["b2cl"].setdefault(pos, []).append({"inum": number, "idt": when, "val": value, "itms": items()})
            return
        for rt, row in rows.items():
            key = ("INTER" if inter else "INTRA", pos, rt)
            bucket = sections["b2cs"].setdefault(key, {"txval": 0.0, "iamt": 0.0, "camt": 0.0, "samt": 0.0, "csamt": 0.0})
            for head in ("txval", "iamt", "camt", "samt"):
                bucket[head] += row[head] * (-1.0 if note else 1.0)

    async def _gstr1_invoice_value(self, document, value):
        """What decides B2CL: an invoice's own value; a credit note's, the invoice it corrects."""
        if document.type != "Credit Note" or not (document.source_document or "").strip():
            return value
        original = await get_model("FinancialDocument").filter(
            company=document.company_id, type="Customer Invoice", number=document.source_document.strip(),
        ).first()
        return abs(original.total_amount * (original.exchange_rate or 1.0)) if original else value

    async def _gstr1_hsn(self, documents, registered_docs):
        """The HSN summary, B2B and B2C apart: per HSN code, unit and rate, the quantity, the
        taxable value and each head of tax. A service (HSN 99…) carries no unit or quantity."""
        if not documents:
            return None
        by_id = {document.id: document for document in documents}
        lines = await get_model("FinancialDocumentLine").filter(
            Q(financial_document__in=list(by_id)) & Q(display_type="Product")
        ).prefetch_related("product", "product__product", "uom", "taxes", "taxes__distribution_lines").all()
        Tax = get_model("Tax")
        missing, rows = [], {"hsn_b2b": {}, "hsn_b2c": {}}
        for line in lines:
            document = by_id[line.financial_document_id]
            template = line.product.product if line.product_id else None
            hsn = ((template.hs_code if template else "") or "").strip()
            if not hsn:
                name = (line.product.display_name if line.product_id else "") or line.description
                if name not in missing:
                    missing.append(name)
                continue
            sign = -1.0 if document.type == "Credit Note" else 1.0
            rate = document.exchange_rate or 1.0
            service = hsn.startswith("99")
            uqc = "NA" if service else (line.uom.gst_uqc_code() if line.uom else "OTH")
            charged = [tax for tax in (line.taxes or []) if not tax.self_assessed]
            rt = sum(tax.rate for tax in charged if tax.vat_category in ("Standard Rate", "Zero Rated"))
            table = "hsn_b2b" if document.id in registered_docs else "hsn_b2c"
            row = rows[table].setdefault((hsn, uqc, rt), {
                "hsn_sc": hsn, "desc": (template.name or "")[:30], "uqc": uqc, "qty": 0.0, "rt": rt,
                "txval": 0.0, "iamt": 0.0, "camt": 0.0, "samt": 0.0, "csamt": 0.0,
            })
            if not service:
                row["qty"] += line.quantity * sign
            row["txval"] += line.subtotal * rate * sign
            for portion in await Tax.split_tax(charged, line.subtotal, line.total - line.subtotal):
                head = {"CGST": "camt", "SGST": "samt"}.get(portion["component"] or "", "iamt")
                row[head] += portion["amount"] * rate * sign
        if missing:
            raise UserError(t_plural(
                "Add the HSN/SAC code to this product before preparing GSTR-1: {products}.",
                "Add the HSN/SAC code to these products before preparing GSTR-1: {products}.",
                count=len(missing), products=summarize_list(missing),
            ))
        out = {}
        for table, grouped in rows.items():
            if grouped:
                out[table] = [
                    {"num": n, **{k: (_r(v) if isinstance(v, float) else v) for k, v in row.items()}}
                    for n, row in enumerate(grouped.values(), start=1)
                ]
        return out or None

    async def _gstr1_doc_issue(self):
        """Documents issued in the month (Table 13): per series, the first and last number,
        how many and how many were cancelled — invoices (1) and credit notes (5)."""
        documents = await get_model("FinancialDocument").filter(
            Q(company=self.company.id) & Q(type__in=["Customer Invoice", "Credit Note"])
            & Q(state__in=["Posted", "Cancelled"]) & Q(number__isnull=False)
            & Q(date__gte=self.date_from) & Q(date__lte=self.date_to)
        ).order_by("number ASC").all()
        out = []
        for doc_num, doc_type, label in (("1", "Customer Invoice", "Invoices for outward supply"), ("5", "Credit Note", "Credit Note")):
            series = {}
            for document in documents:
                if document.type == doc_type and (document.number or "").strip():
                    series.setdefault(document.journal_id, []).append(document)
            docs = []
            for n, issued in enumerate(series.values(), start=1):
                cancelled = sum(1 for d in issued if d.state == "Cancelled")
                docs.append({
                    "num": n, "from": issued[0].number, "to": issued[-1].number,
                    "totnum": len(issued), "cancel": cancelled, "net_issue": len(issued) - cancelled,
                })
            if docs:
                out.append({"doc_num": doc_num, "doc_typ": label, "docs": docs})
        return out
