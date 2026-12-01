# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Demo seeding for the Documents app.

Real files must be *generated* (a folder tree of empty records looks broken), and
a believable hub shows version history, a lifecycle spread, a filed-from-a-record
link, a pending request and an external link. None of that is expressible in
declarative YAML, so demo records are seeded here in code — gated on demo mode,
idempotent via a param flag — which also exercises the upload→version pipeline.
"""
import base64

import fitz

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.middleware import get_param, set_param


def _pdf(title, lines):
    """Build a compact 1-page demo PDF (title + body). Returns raw bytes."""
    doc = fitz.open()
    page = doc.new_page()  # 595 x 842
    page.insert_text((72, 92), title, fontsize=17, fontname="hebo")
    y = 130
    for ln in lines:
        page.insert_textbox(fitz.Rect(72, y, 523, y + 60), ln, fontsize=11, fontname="helv")
        y += 44
    return doc.tobytes()


def _b64(title, lines, filename="document.pdf"):
    return f"{filename};application/pdf;base64," + base64.b64encode(_pdf(title, lines)).decode()


async def _contact(identifier):
    return await get_model("Contact").filter(identifier=identifier).first()


async def seed_demo(env):
    if await get_param("demo") != "true":
        return
    if await get_param("documents_demo_seeded") == "true":
        return

    Folder = get_model("DocumentFolder")
    Tag = get_model("DocumentTag")
    Facet = get_model("DocumentTagCategory")
    Document = get_model("Document")

    company = await get_user_company(env.user) if env.user else None
    if company is None:
        company = await get_model("Company").filter().first()
    cid = company.id if company else None
    # env.user is unset during post_install, so fall back to the first real user
    # so demo documents have a believable owner (and "My Documents" has content).
    owner = env.user or await get_model("User").filter().first()
    oid = owner.id if owner else None

    # --- Facets + tags ----------------------------------------------------------
    conf = (await Facet.create(name="Confidentiality", sequence=1))[0]
    dept = (await Facet.create(name="Department", sequence=2))[0]
    t_public = (await Tag.create(name="Public", category=conf.id, color="green"))[0]
    t_internal = (await Tag.create(name="Internal", category=conf.id, color="blue"))[0]
    t_restricted = (await Tag.create(name="Restricted", category=conf.id, color="red"))[0]
    t_legal = (await Tag.create(name="Legal", category=dept.id, color="grape"))[0]
    t_hr = (await Tag.create(name="HR", category=dept.id, color="teal"))[0]
    t_finance = (await Tag.create(name="Finance", category=dept.id, color="orange"))[0]

    # --- Folder tree ------------------------------------------------------------
    legal = (await Folder.create(name="Legal", company=cid, owner=oid, icon="Scale"))[0]
    contracts = (await Folder.create(name="Contracts", parent=legal.id, company=cid, owner=oid,
                                     default_tags=[["link", t_legal.id], ["link", t_internal.id]]))[0]
    hr = (await Folder.create(name="HR", company=cid, owner=oid, icon="Users",
                              default_tags=[["link", t_hr.id]]))[0]
    finance = (await Folder.create(name="Finance", company=cid, owner=oid, icon="Wallet",
                                   default_tags=[["link", t_finance.id], ["link", t_restricted.id]],
                                   retention_days=3650))[0]
    projects = (await Folder.create(name="Projects", company=cid, owner=oid, icon="FolderKanban"))[0]

    # --- Documents (with version history + a lifecycle spread) ------------------
    # Master Services Agreement — two versions, validated, filed from a customer.
    customer = await _contact("demo_customer_aurora_consulting")
    msa = (await Document.create(
        name="Master Services Agreement", folder=contracts.id, company=cid, owner=oid,
        tags=[["link", t_restricted.id]],
        res_model=("Contact" if customer else None), res_id=(customer.id if customer else None),
        upload=_b64("Master Services Agreement — v1", [
            "This Master Services Agreement sets out the terms under which services are provided.",
            "Draft circulated for legal review.",
        ], "msa.pdf"),
    ))[0]
    await msa.update(upload=_b64("Master Services Agreement — v2 (executed)", [
        "This Master Services Agreement sets out the terms under which services are provided.",
        "Executed copy incorporating the negotiated liability cap and payment terms.",
    ], "msa.pdf"))
    await msa.update(status="Validated")

    # Employee Handbook — in review.
    handbook = (await Document.create(
        name="Employee Handbook", folder=hr.id, company=cid, owner=oid,
        upload=_b64("Employee Handbook", [
            "Company policies, code of conduct, leave, benefits and the disciplinary process.",
        ], "handbook.pdf"),
    ))[0]
    await handbook.update(status="In Review")

    # Q2 Financial Report — validated, restricted (inherits folder default tags).
    q2 = (await Document.create(
        name="Q2 Financial Report", folder=finance.id, company=cid, owner=oid,
        upload=_b64("Q2 Financial Report", [
            "Consolidated revenue, margin and cash position for the second quarter.",
        ], "q2-report.pdf"),
    ))[0]
    await q2.update(status="Validated")

    # Project Brief — draft.
    await Document.create(
        name="Project Brief — Website Refresh", folder=projects.id, company=cid, owner=oid,
        upload=_b64("Project Brief — Website Refresh", [
            "Goals, scope, milestones and success metrics for the website refresh.",
        ], "brief.pdf"),
    )

    # An external link (no bytes).
    await Document.create(
        name="Brand Guidelines (Figma)", folder=projects.id, company=cid, owner=oid,
        doc_type="Link", url="https://www.figma.com/file/demo/brand-guidelines",
        tags=[["link", t_public.id]],
    )

    # A pending document request.
    await Document.create(
        name="Signed W-9 — New Vendor", folder=finance.id, company=cid, owner=oid,
        doc_type="Requested", assigned_to=oid, requested_by=oid,
        request_email="ap@example.com",
    )

    # A folder shared with a customer in their portal: they download the onboarding pack
    # and upload their paperwork into it (Portal Uploads is switched on with it).
    if customer:
        client = (await Folder.create(
            name="Aurora Consulting — Shared", company=cid, owner=oid, icon="Share2",
            portal_contact=customer.id, allow_portal_upload=True,
        ))[0]
        await Document.create(
            name="Onboarding Pack", folder=client.id, company=cid, owner=oid,
            upload=_b64("Onboarding Pack", [
                "Welcome! This pack covers contacts, invoicing and how to send us documents.",
                "Upload signed forms straight into this folder from your portal.",
            ], "onboarding-pack.pdf"),
        )
        settings = await get_model("Configuration").new({"documents_allow_portal_upload": True})
        await settings.action_save()

    await set_param("documents_demo_seeded", "true")
