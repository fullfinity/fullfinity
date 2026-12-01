# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Public + internal routes for the drag-and-drop editor and the signing page.

Two audiences, one Preact island (`SignEditor`), driven by a `mode` prop:
  • Sender  — GET /sign/prepare/{id}   (auth=user)   places fields, assigns roles
  • Signer  — GET /sign/{token}        (auth=public) fills their fields, signs

The React app ships compiled, so the field-placement editor can't be a backend
widget — it lives here as a server-rendered page hosting the island. Page images
are rasterized server-side and embedded as data URLs, so the browser never needs
access to the source PDF itself.
"""
import base64
import os
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import attachment_bytes, elevate, env_ctx, get_model, t
from fullfinity.engine.utils import build_file_url
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.i18n import t as _translate
from fullfinity.engine.jinja_filters import install_translation_global
from fullfinity.engine.translation import _iter_t_call_strings
from fullfinity.engine.exceptions import AccessError, MissingError, UserError
from fullfinity.engine.logging import setup_logger
from fullfinity.engine.base import client_ip

from ..models import _pdf_overlay as ov

logger = setup_logger()

_TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
_env = install_translation_global(
    Environment(loader=FileSystemLoader(_TEMPLATE_DIR), autoescape=True)
)


async def _attachment_bytes(att_id):
    if not att_id:
        return None
    att = await get_model("Attachment").filter(id=att_id).first()
    if not att:
        return None
    return await attachment_bytes(att)


async def _page_data(document_id):
    """Rasterize the source PDF to per-page data URLs the island overlays onto."""
    src = await _attachment_bytes(document_id)
    if not src:
        return []
    sizes = ov.page_sizes(src)
    pages = ov.rasterize_pages(src)
    out = []
    for (w, h), png in zip(sizes, pages):
        out.append({
            "width": w, "height": h,
            "image": "data:image/png;base64," + base64.b64encode(png).decode(),
        })
    return out


#: Lifetime of the signed URL a signing page hands out for a captured signature image.
#: The images are private; the URL is minted only after the page checked the token (or the
#: user's access, when preparing), so it is the page's own access lasting a little longer.
_SIGNATURE_URL_TTL = 900


async def _serialize_fields(request_record):
    await request_record.fetch_related("fields")
    fields = []
    for f in sorted(request_record.fields or [], key=lambda x: (x.page, x.id)):
        sig_url = (
            build_file_url(f.value_signature, ttl=_SIGNATURE_URL_TTL, relative=True)
            if f.value_signature else None
        )
        fields.append({
            "id": f.id, "page": f.page, "type": f.field_type,
            "x": f.pos_x, "y": f.pos_y, "w": f.width, "h": f.height,
            "role_id": f.role_id, "required": f.required, "label": f.label or "",
            "value_text": f.value_text or "", "value_checked": f.value_checked,
            "value_signature_url": sig_url, "filled": f.filled,
        })
    return fields


async def _serialize_roles(request_record):
    await request_record.fetch_related("roles")
    return [{"id": r.id, "name": r.name, "color": r.color, "sequence": r.sequence}
            for r in sorted(request_record.roles or [], key=lambda x: x.sequence)]



# The island's own text, read from the island itself — so the page ships exactly the strings
# the island asks `t()` for, and adding one there needs nothing here.
_ISLAND_JS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "static", "src", "js", "sign_app.js")
with open(_ISLAND_JS, encoding="utf-8") as _fh:
    _ISLAND_STRINGS = sorted(set(_iter_t_call_strings(_fh.read())))


def _island_translations():
    """{English: translated} for the island's strings, in the page's language — what
    `window.fullfinity.t` reads. The raw templates: the island interpolates its own params."""
    translated = {}
    for text in _ISLAND_STRINGS:
        value = _translate(text)
        if value != text:
            translated[text] = value
    return translated


def _render_page(props, title):
    html = _env.get_template("sign_page.jinja").render(
        props=props, page_title=title, translations=_island_translations())
    return HTMLResponse(content=html)


class SignController(Controller):
    _name = "esignature_sign"

    # ------------------------------------------------------------- prepare
    @route("/sign/prepare/{request_id:int}", methods=["GET"], auth="user")
    async def prepare_page(self, request: Request, request_id: int):
        SignatureRequest = get_model("SignatureRequest")
        # auth=user → record rules scope this to the owner/manager automatically.
        req = await SignatureRequest.filter(id=request_id).first()
        if not req:
            raise AccessError(t("Document not found."))
        if not req.document:
            raise UserError(t("Upload a document before preparing it."))
        props = {
            "mode": "prepare",
            "requestId": req.id,
            "title": req.name,
            "state": req.state,
            "saveUrl": f"/sign/prepare/{req.id}/save",
            "backUrl": f"/app/esignature_root_menu/signature_request_action/{req.id}",
            "fieldTypes": ov.FIELD_TYPES,
            "pages": await _page_data(req.document),
            "roles": await _serialize_roles(req),
            "fields": await _serialize_fields(req),
        }
        return _render_page(props, req.name)

    @route("/sign/prepare/{request_id:int}/save", methods=["POST"], auth="user")
    async def prepare_save(self, request: Request, request_id: int):
        SignatureRequest = get_model("SignatureRequest")
        SignatureField = get_model("SignatureField")
        SignatureRole = get_model("SignatureRole")
        req = await SignatureRequest.filter(id=request_id).first()
        if not req:
            raise AccessError(t("Document not found."))
        if req.state != "Draft":
            raise UserError(t("Only a draft document can be edited."))
        payload = await request.json()

        # Reconcile roles: client sends the full desired set (existing keep their id,
        # new ones carry a negative temp id). Rebuild the field set wholesale — the
        # editor owns the layout, so replace rather than diff.
        role_temp_map = {}
        incoming_roles = payload.get("roles", [])
        await req.fetch_related("roles")
        keep_role_ids = {r.get("id") for r in incoming_roles if isinstance(r.get("id"), int) and r["id"] > 0}
        for existing in list(req.roles or []):
            if existing.id not in keep_role_ids:
                await existing.delete()
        for r in incoming_roles:
            rid = r.get("id")
            if isinstance(rid, int) and rid > 0:
                # Only this document's own roles: an id from another document (sent or
                # completed, any company) used to be renamed and recoloured on request.
                role = await SignatureRole.filter(id=rid, request=req.id).first()
                if role:
                    await role.update(name=r.get("name") or role.name, color=r.get("color") or role.color,
                                      sequence=r.get("sequence", role.sequence))
                    role_temp_map[rid] = rid
            else:
                created = (await SignatureRole.create(
                    request=req.id, name=r.get("name") or "Signer",
                    color=r.get("color") or "indigo", sequence=r.get("sequence", 1)))[0]
                role_temp_map[rid] = created.id

        # Replace fields wholesale.
        await req.fetch_related("fields")
        for existing in list(req.fields or []):
            await existing.delete()
        for f in payload.get("fields", []):
            # A field belongs to one of THIS document's roles — never an arbitrary role id
            # the browser sends (that linked fields to other documents' roles).
            if f.get("role_id") not in role_temp_map:
                raise UserError(t("A field is assigned to a role that is not on this document."))
            await SignatureField.create(
                request=req.id,
                role=role_temp_map[f.get("role_id")],
                field_type=f.get("type", "Signature"),
                page=int(f.get("page", 0)),
                pos_x=float(f.get("x", 0)), pos_y=float(f.get("y", 0)),
                width=float(f.get("w", 0.2)), height=float(f.get("h", 0.04)),
                required=bool(f.get("required", True)), label=f.get("label") or "",
            )
        return JSONResponse({"type": "ok", "fields": len(payload.get("fields", []))})

    # -------------------------------------------------------------- signing
    async def _signer_by_token(self, token):
        """Resolve a signer + its request by opaque token, under elevation (the
        signer is not an authenticated system user)."""
        with elevate():
            signer = await get_model("SignatureSigner").filter(access_token=token).first()
            if not signer:
                raise AccessError(t("This signing link is invalid or has expired."))
            req = await get_model("SignatureRequest").filter(id=signer.request_id).first()
            if not req:
                raise MissingError(t("Document not found."))
            return signer, req

    @route("/sign/{token}", methods=["GET"], auth="public")
    async def sign_page(self, request: Request, token: str):
        signer, req = await self._signer_by_token(token)
        with elevate():
            if req.state in ("Completed",):
                signed_url = f"/sign/{token}/document" if req.signed_document else None
                return _render_page({"mode": "done", "title": req.name, "signedUrl": signed_url,
                                     "signerName": signer.name}, req.name)
            if req.state in ("Cancelled", "Declined", "Expired"):
                # The status as the signer reads it — a Selection value, translated like one.
                return _render_page({"mode": "closed", "title": req.name, "state": _translate(req.state)},
                                    req.name)
            await req.record_view(signer, ip=client_ip(request))
            Configuration = get_model("Configuration")
            consent = await Configuration.get_config("esignature_consent_text", req.company_id)
            require_otp = bool(await Configuration.get_config("esignature_require_otp", req.company_id))
            props = {
                "mode": "sign",
                "token": token,
                "title": req.name,
                "state": req.state,
                "submitUrl": f"/sign/{token}/submit",
                "declineUrl": f"/sign/{token}/decline",
                "requestOtpUrl": f"/sign/{token}/request-otp",
                "verifyOtpUrl": f"/sign/{token}/verify-otp",
                "otpRequired": require_otp,
                "otpVerified": bool(signer.otp_verified),
                "signerName": signer.name,
                "signerEmail": signer.email,
                "signerRoleId": signer.role_id,
                "signerState": signer.state,
                "consent": consent or "",
                "fieldTypes": ov.FIELD_TYPES,
                "pages": await _page_data(req.document),
                "roles": await _serialize_roles(req),
                "fields": await _serialize_fields(req),
            }
        return _render_page(props, req.name)

    @route("/sign/{token}/document", methods=["GET"], auth="public")
    async def sign_document(self, request: Request, token: str):
        """The executed document, for one of its signers. The PDF is a private attachment
        (never `/filestore/view/<id>` to the public); holding a signer's token is what
        authorises it, and only once the request is complete."""
        signer, req = await self._signer_by_token(token)
        with elevate():
            if req.state != "Completed" or not req.signed_document:
                raise MissingError(t("The signed document is not available yet."))
            att = await get_model("Attachment").filter(id=req.signed_document).first()
            content = await attachment_bytes(att) if att else None
        if not content:
            raise MissingError(t("The signed document is not available yet."))
        filename = quote(att.name or "signed.pdf", safe="")
        return Response(
            content=content,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f"inline; filename*=UTF-8''{filename}",
                "Cache-Control": "private, no-store",
            },
        )

    @route("/sign/{token}/request-otp", methods=["POST"], auth="public")
    async def sign_request_otp(self, request: Request, token: str):
        signer, req = await self._signer_by_token(token)
        try:
            with elevate():
                await req.send_otp(signer)
        except UserError:
            raise
        except Exception:
            logger.exception("Verification code for signer %s could not be sent", signer.id)
            raise UserError(t(
                "We could not send your verification code. Try again in a moment, or ask the "
                "sender to check their email settings."
            ))
        return JSONResponse({"type": "ok"})

    @route("/sign/{token}/verify-otp", methods=["POST"], auth="public")
    async def sign_verify_otp(self, request: Request, token: str):
        signer, req = await self._signer_by_token(token)
        payload = await request.json()
        with elevate():
            ok = await req.verify_otp(signer, payload.get("code"))
        if not ok:
            raise UserError(t("That code is incorrect or has expired."))
        return JSONResponse({"type": "ok"})

    @route("/sign/{token}/submit", methods=["POST"], auth="public")
    async def sign_submit(self, request: Request, token: str):
        signer, req = await self._signer_by_token(token)
        payload = await request.json()
        if not payload.get("consent"):
            raise UserError(t("You must accept the consent statement to sign."))
        raw_values = payload.get("fields", {})
        # Strip data-URL prefixes from signature PNGs → raw base64 for the filestore.
        values = {}
        for k, v in raw_values.items():
            if isinstance(v, str) and v.startswith("data:") and "," in v:
                v = v.split(",", 1)[1]
            values[k] = v
        with elevate():
            await req.submit_signature(
                signer, values, ip=client_ip(request),
                typed_name=payload.get("typed_name"),
                user_agent=request.headers.get("user-agent"),
                consent_text=payload.get("consent_text"))
            await req.fetch_related("signed_document")
            done = req.state == "Completed"
            signed_url = f"/sign/{token}/document" if (done and req.signed_document) else None
        return JSONResponse({"type": "ok", "completed": done, "signedUrl": signed_url})

    @route("/sign/{token}/decline", methods=["POST"], auth="public")
    async def sign_decline(self, request: Request, token: str):
        signer, req = await self._signer_by_token(token)
        payload = await request.json()
        with elevate():
            await req.decline(signer, reason=payload.get("reason"), ip=client_ip(request))
        return JSONResponse({"type": "ok"})
