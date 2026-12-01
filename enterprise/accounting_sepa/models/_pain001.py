# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""ISO 20022 pain.001.001.03 (Customer Credit Transfer Initiation) builder.

Maps a set of outbound (vendor) payments to the SEPA credit-transfer XML banks accept for
bulk upload. pain.001.001.03 is the most widely-accepted SEPA CT version; when a BIC is
absent we emit the `Othr/Id = NOTPROVIDED` marker the schema allows (IBAN-only routing).

Prefixed helper module — not a model file. Mirrors einvoice/_ubl.py's lxml/Decimal pattern.
"""

from decimal import Decimal, ROUND_HALF_UP

from lxml import etree

NS = "urn:iso:std:iso:20022:tech:xsd:pain.001.001.03"


def _q(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _el(parent, tag, text=None):
    el = etree.SubElement(parent, f"{{{NS}}}{tag}")
    if text is not None:
        el.text = str(text)
    return el


def _agent(fin_instn_id, bic):
    # FinInstnId: a BIC when we have one, else the SEPA IBAN-only marker.
    if bic:
        _el(fin_instn_id, "BIC", bic)
    else:
        _el(_el(fin_instn_id, "Othr"), "Id", "NOTPROVIDED")


def build_pain001(*, msg_id, created_iso, execution_date, debtor_name, debtor_iban, debtor_bic, payments, currency="EUR"):
    """Return the pain.001 XML text.

    `created_iso` is the ISO-8601 creation timestamp (passed in — no clock in here).
    `payments` is a list of dicts: end_to_end_id, amount, creditor_name, creditor_iban,
    creditor_bic (optional), remittance (optional).
    """
    total = _q(sum(p["amount"] for p in payments))
    n = len(payments)

    doc = etree.Element(f"{{{NS}}}Document", nsmap={None: NS})
    root = _el(doc, "CstmrCdtTrfInitn")

    hdr = _el(root, "GrpHdr")
    _el(hdr, "MsgId", msg_id)
    _el(hdr, "CreDtTm", created_iso)
    _el(hdr, "NbOfTxs", n)
    _el(hdr, "CtrlSum", f"{total:.2f}")
    _el(_el(hdr, "InitgPty"), "Nm", debtor_name)

    inf = _el(root, "PmtInf")
    _el(inf, "PmtInfId", msg_id)
    _el(inf, "PmtMtd", "TRF")
    _el(inf, "BtchBookg", "true")
    _el(inf, "NbOfTxs", n)
    _el(inf, "CtrlSum", f"{total:.2f}")
    _el(_el(_el(inf, "PmtTpInf"), "SvcLvl"), "Cd", "SEPA")
    _el(inf, "ReqdExctnDt", execution_date.strftime("%Y-%m-%d"))
    _el(_el(inf, "Dbtr"), "Nm", debtor_name)
    _el(_el(_el(inf, "DbtrAcct"), "Id"), "IBAN", debtor_iban)
    _agent(_el(_el(inf, "DbtrAgt"), "FinInstnId"), debtor_bic)
    _el(inf, "ChrgBr", "SLEV")

    for p in payments:
        tx = _el(inf, "CdtTrfTxInf")
        _el(_el(tx, "PmtId"), "EndToEndId", p["end_to_end_id"])
        amt = _el(_el(tx, "Amt"), "InstdAmt", f"{_q(p['amount']):.2f}")
        amt.set("Ccy", currency)
        _agent(_el(_el(tx, "CdtrAgt"), "FinInstnId"), p.get("creditor_bic"))
        _el(_el(tx, "Cdtr"), "Nm", p["creditor_name"])
        _el(_el(_el(tx, "CdtrAcct"), "Id"), "IBAN", p["creditor_iban"])
        remittance = (p.get("remittance") or "").strip()
        if remittance:
            _el(_el(tx, "RmtInf"), "Ustrd", remittance[:140])

    return etree.tostring(doc, xml_declaration=True, encoding="UTF-8", pretty_print=True).decode("utf-8")
