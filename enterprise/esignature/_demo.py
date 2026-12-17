# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Demo seeding for the Sign app.

The central artifact is a binary PDF that must be *generated*, and a realistic
demo includes a fully-completed, stamped document with its certificate — neither
of which declarative YAML can express. So demo records are seeded here in code
(gated on demo mode, idempotent via a param flag), which doubles as an end-to-end
exercise of the whole pipeline: generate → place fields → send → sign → stamp.
"""
import base64
from datetime import timedelta

import fitz

from fullfinity.engine.base import company_today, get_model, get_user_company
from fullfinity.engine.middleware import get_param, set_param

from .models import _pdf_overlay as ov


_NDA_LINES = [
    "This Mutual Non-Disclosure Agreement governs the exchange of confidential "
    "information between the parties for the purpose of evaluating a business "
    "relationship. Each party agrees to protect the other's confidential "
    "information with the same care it applies to its own.",
    "This Agreement remains in effect for two (2) years from the date of "
    "the last signature below.",
]


def _pdf(title, lines, sign_labels):
    """Build a compact 1-page demo PDF: a title, body text, and labelled
    signature/date/name lines near the bottom. Returns raw bytes."""
    doc = fitz.open()
    page = doc.new_page()  # 595 x 842
    page.insert_text((72, 92), title, fontsize=17, fontname="hebo")
    y = 130
    for ln in lines:
        page.insert_textbox(fitz.Rect(72, y, 523, y + 40), ln, fontsize=11, fontname="helv")
        y += 30
    ly = 700
    for lab in sign_labels:
        page.insert_text((72, ly), lab[0], fontsize=10, fontname="helv")
        page.insert_text((330, ly), lab[1], fontsize=10, fontname="helv")
        ly += 54
    return doc.tobytes()


def _b64_doc(*args):
    return "demo.pdf;application/pdf;base64," + base64.b64encode(_pdf(*args)).decode()


async def _contact(identifier):
    return await get_model("Contact").filter(identifier=identifier).first()


async def seed_demo(env):
    if await get_param("demo") != "true":
        return
    if await get_param("esignature_demo_seeded") == "true":
        return

    SignatureRequest = get_model("SignatureRequest")
    SignatureRole = get_model("SignatureRole")
    SignatureField = get_model("SignatureField")
    SignatureSigner = get_model("SignatureSigner")
    User = get_model("User")

    company = await get_user_company(env.user) if env.user else None
    if company is None:
        company = await get_model("Company").filter().first()
    owner = env.user or await User.filter().first()

    nda_lines = _NDA_LINES
    offer_lines = [
        "We are delighted to offer you the position of Senior Product Designer at "
        "a starting annual salary of $128,000, with a start date to be mutually "
        "agreed. This offer is contingent on the terms set out in the attached "
        "employment terms.",
        "Please sign below to accept this offer.",
    ]

    # --- 1) Reusable template: Mutual NDA ---------------------------------------
    tmpl = (await SignatureRequest.create(
        name="Mutual NDA (Template)", is_template=True, signing_mode="All at once",
        document=_b64_doc("Mutual Non-Disclosure Agreement", nda_lines,
                          [("Company signature:", "Date:"), ("Counterparty signature:", "Date:")]),
        company=company.id if company else None,
    ))[0]
    company_role = (await SignatureRole.create(request=tmpl.id, name="Company", sequence=1))[0]
    other_role = (await SignatureRole.create(request=tmpl.id, name="Counterparty", sequence=2))[0]
    await _place_nda_fields(SignatureField, tmpl, company_role, other_role)

    # --- 2) In-flight request awaiting signature --------------------------------
    counterparty = await _contact("demo_customer_pinnacle_design")
    inflight = (await SignatureRequest.create(
        name="Mutual NDA — Pinnacle Design", signing_mode="All at once",
        company=company.id if company else None, user=owner.id if owner else None,
        document=_b64_doc("Mutual Non-Disclosure Agreement", nda_lines,
                          [("Company signature:", "Date:"), ("Counterparty signature:", "Date:")]),
    ))[0]
    r_co = (await SignatureRole.create(request=inflight.id, name="Company", sequence=1))[0]
    r_cp = (await SignatureRole.create(request=inflight.id, name="Counterparty", sequence=2))[0]
    await _place_nda_fields(SignatureField, inflight, r_co, r_cp)
    await SignatureSigner.create(request=inflight.id, role=r_co.id, name=(owner.name if owner else "Our Company"),
                                 email=(owner.email if owner and owner.email else "legal@example.com"), signing_order=1)
    await SignatureSigner.create(request=inflight.id, role=r_cp.id,
                                 contact=counterparty.id if counterparty else None,
                                 name=(counterparty.name if counterparty else "Pinnacle Design"),
                                 email=(counterparty.email if counterparty and counterparty.email else "signer@pinnacle.example"),
                                 signing_order=1)
    await inflight.action_send()

    # --- 3) A fully completed, stamped document (exercises the real flow) --------
    signed_contact = await _contact("demo_customer_aurora_consulting")
    completed = (await SignatureRequest.create(
        name="Employment Offer — Aurora Consulting", signing_mode="In order",
        company=company.id if company else None, user=owner.id if owner else None,
        document=_b64_doc("Employment Offer Letter", offer_lines,
                          [("Employer signature:", "Date:"), ("Candidate signature:", "Full name:")]),
    ))[0]
    e_role = (await SignatureRole.create(request=completed.id, name="Employer", sequence=1))[0]
    c_role = (await SignatureRole.create(request=completed.id, name="Candidate", sequence=2))[0]
    # Employer: signature + date. Candidate: signature + printed name.
    await SignatureField.create(request=completed.id, role=e_role.id, field_type="Signature",
                                page=0, pos_x=0.14, pos_y=0.827, width=0.24, height=0.045)
    await SignatureField.create(request=completed.id, role=e_role.id, field_type="Date",
                                page=0, pos_x=0.60, pos_y=0.833, width=0.20, height=0.03)
    await SignatureField.create(request=completed.id, role=c_role.id, field_type="Signature",
                                page=0, pos_x=0.14, pos_y=0.891, width=0.24, height=0.045)
    await SignatureField.create(request=completed.id, role=c_role.id, field_type="Text",
                                page=0, pos_x=0.60, pos_y=0.897, width=0.28, height=0.03)
    emp = (await SignatureSigner.create(request=completed.id, role=e_role.id,
                                        name=(owner.name if owner else "HR Team"),
                                        email=(owner.email if owner and owner.email else "hr@example.com"),
                                        signing_order=1))[0]
    cand = (await SignatureSigner.create(request=completed.id, role=c_role.id,
                                         contact=signed_contact.id if signed_contact else None,
                                         name=(signed_contact.name if signed_contact else "Aurora Consulting"),
                                         email=(signed_contact.email if signed_contact and signed_contact.email else "candidate@aurora.example"),
                                         signing_order=2))[0]
    await completed.action_send()
    await _sign_all(completed, emp, "192.0.2.10")
    await _sign_all(completed, cand, "203.0.113.24")

    # --- 4) Signed by us, waiting on the counterparty (In order) ---------------
    northwind = await _contact("demo_customer_northwind_traders")
    partial, ours, _theirs = await _nda_request(
        "Mutual NDA — Northwind Traders", "In order", northwind, "Northwind Traders",
        company, owner,
    )
    await partial.action_send()
    await _sign_all(partial, ours, "192.0.2.10")

    # --- 5) Declined by the counterparty -----------------------------------------
    summit = await _contact("demo_customer_summit_works")
    declined, _ours, theirs = await _nda_request(
        "Mutual NDA — Summit Works", "All at once", summit, "Summit Works", company, owner,
    )
    await declined.action_send()
    await declined.decline(
        theirs, reason="Our legal team only signs on our own NDA template — please use ours.",
        ip="198.51.100.7",
    )

    # --- 6) Never signed before its deadline: expired by the daily sweep ---------
    nova = await _contact("demo_customer_nova_tech")
    expired, _ours, _theirs = await _nda_request(
        "Mutual NDA — Nova Tech", "All at once", nova, "Nova Tech", company, owner,
        expiration_date=await company_today(company) - timedelta(days=3),
    )
    await expired.action_send()
    await SignatureRequest.cron_expire()

    await set_param("esignature_demo_seeded", "true")


async def _nda_request(name, signing_mode, contact, fallback_name, company, owner, **extra):
    """An NDA between the company and one counterparty, ready to send.
    Returns (request, our signer, their signer)."""
    SignatureRequest = get_model("SignatureRequest")
    SignatureRole = get_model("SignatureRole")
    SignatureSigner = get_model("SignatureSigner")
    req = (await SignatureRequest.create(
        name=name, signing_mode=signing_mode,
        company=company.id if company else None, user=owner.id if owner else None,
        document=_b64_doc("Mutual Non-Disclosure Agreement", _NDA_LINES,
                          [("Company signature:", "Date:"), ("Counterparty signature:", "Date:")]),
        **extra,
    ))[0]
    r_co = (await SignatureRole.create(request=req.id, name="Company", sequence=1))[0]
    r_cp = (await SignatureRole.create(request=req.id, name="Counterparty", sequence=2))[0]
    await _place_nda_fields(get_model("SignatureField"), req, r_co, r_cp)
    ours = (await SignatureSigner.create(
        request=req.id, role=r_co.id, name=(owner.name if owner else "Our Company"),
        email=(owner.email if owner and owner.email else "legal@example.com"), signing_order=1,
    ))[0]
    theirs = (await SignatureSigner.create(
        request=req.id, role=r_cp.id, contact=contact.id if contact else None,
        name=(contact.name if contact else fallback_name),
        email=(contact.email if contact and contact.email else "signer@counterparty.example"),
        signing_order=2,
    ))[0]
    return req, ours, theirs


async def _place_nda_fields(SignatureField, req, company_role, other_role):
    # Company signature + date on the first labelled line; counterparty on the second.
    await SignatureField.create(request=req.id, role=company_role.id, field_type="Signature",
                                page=0, pos_x=0.30, pos_y=0.827, width=0.24, height=0.045)
    await SignatureField.create(request=req.id, role=company_role.id, field_type="Date",
                                page=0, pos_x=0.60, pos_y=0.833, width=0.20, height=0.03)
    await SignatureField.create(request=req.id, role=other_role.id, field_type="Signature",
                                page=0, pos_x=0.40, pos_y=0.891, width=0.24, height=0.045)
    await SignatureField.create(request=req.id, role=other_role.id, field_type="Date",
                                page=0, pos_x=0.60, pos_y=0.897, width=0.20, height=0.03)


async def _sign_all(req, signer, ip):
    """Fill every field for one signer with generated values and submit."""
    await req.fetch_related("fields")
    values = {}
    for f in req.fields:
        if f.role_id != signer.role_id:
            continue
        if f.field_type in ("Signature", "Initials"):
            values[str(f.id)] = base64.b64encode(ov.render_signature_text(signer.name)).decode()
        elif f.field_type == "Checkbox":
            values[str(f.id)] = True
        elif f.field_type == "Date":
            values[str(f.id)] = "2026-07-11"
        else:
            values[str(f.id)] = signer.name
    await req.submit_signature(
        signer, values, ip=ip,
        user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
        consent_text="I agree that my electronic signature is the legal equivalent of my handwritten signature.")
