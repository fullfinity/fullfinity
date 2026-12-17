# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from html import escape as html_escape
import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.logging import setup_logger
from fullfinity.engine.middleware import get_param

from . import _pdf_overlay as ov
from ._certificate import build_certificate

logger = setup_logger()


def _utcnow():
    return datetime.now(timezone.utc)


def _fmt(dt):
    if not dt:
        return ""
    if isinstance(dt, str):
        return dt
    return dt.strftime("%Y-%m-%d %H:%M UTC")


async def _attachment_bytes(att_id):
    """Read a File-field attachment's raw bytes off the filestore, given its id.

    `File` fields store the Attachment's id, so callers pass `self.document` /
    `field.value_signature` directly — we resolve the record and read the bytes."""
    if not att_id:
        return None
    att = await get_model("Attachment").filter(id=att_id).first()
    if not att:
        return None
    return await attachment_bytes(att)


async def _store_pdf(pdf_bytes, filename, record_id, field):
    """Persist generated PDF bytes as a PRIVATE Attachment; return its id.

    Never public: `/filestore/view/<id>` serves a public attachment to anyone, and ids are
    sequential, so a public executed contract is one enumeration away from every visitor.
    Staff reach it through the request's own access rules; a signer through the
    token-checked `/sign/<token>/document` route."""
    Attachment = get_model("Attachment")
    with elevate():
        return await Attachment.create_from_file(
            base64.b64encode(pdf_bytes).decode(),
            filename,
            model="SignatureRequest",
            record=record_id,
            field=field,
            is_public=False,
        )


#: Wrong verification codes a signer may enter before the code is burned and a new one must
#: be requested. Six digits and ten minutes leave 10^6 guesses; this leaves five per code.
OTP_MAX_ATTEMPTS = 5
#: How long a code (and its failure count) lives.
OTP_TTL = 600
#: Verification codes one signing link may request per window — each one is an email.
OTP_MAX_SENDS = 5
OTP_SEND_WINDOW = 3600


class SignatureRequest(Model):
    """A document sent out for electronic signature.

    Owns the source PDF, the placed fields, the roles and their signers, the
    append-only event log, and — once everyone has signed — the stamped output
    plus its completion certificate. A **template** is simply a saved request
    (`is_template=True`) with no signers, cloned onto a fresh request on use, so
    there is one set of models for both ad-hoc and templated signing rather than
    a parallel template/field/role hierarchy."""

    _verbose_name = "Signature Request"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "code")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope and period are stated rather than assumed.
    _numbering = {
        "code": {
            "when": "create",
            "sequence": "esignature_seq",
            "date": None,
        },
    }
    # The document title is the human-readable label (templates carry no code).
    _name_field = "name"
    _track = True
    _order_by = ["id DESC"]

    # Once a request is sent, its setup (document, signers, fields, terms) is frozen
    # in the UI — you cannot retro-edit a document people are signing. Enforced at the
    # view layer; the state machine writes through code and is unaffected.
    _controlled_edits = [{
        "rows": False,
        "condition": "Q(state__in=['Sent', 'Partially Signed', 'Completed', 'Declined', 'Cancelled', 'Expired'])",
        "exclusions": [],
    }]
    _collaborate = True
    _follow_fields = ["user"]

    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The engine fills it from `_numbering` before the
    # row is written, and the column carries NO `default=`: `_fill_numbered_fields` skips
    # a column that already holds a value, so a "Draft" placeholder is what every row
    # would land with — and the second one dies on this constraint.
    code = Char(max_length=32, description="Reference", index=True)
    name = Char(max_length=255, required=True, description="Document")

    state = Selection(
        choices=["Draft", "Sent", "Partially Signed", "Completed", "Declined", "Cancelled", "Expired"],
        default="Draft",
        description="Status",
    )

    company = ManyToOne(
        "Company",
        related_name="signature_requests",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    user = ManyToOne(
        "User",
        related_name="signature_requests",
        description="Sent By",
        default=lambda self: (env_ctx.get().user.id if env_ctx.get().user else None),
        on_delete="SET NULL",
    )
    # Source PDF (uploaded via FileInput) and the finished, stamped output. Both
    # are File fields — Attachment-backed under the hood, so `self.document` is an
    # attachment id. Both stay private: the source is read server-side to rasterize,
    # and the executed output reaches a signer only through their token-checked
    # `/sign/<token>/document` route (staff through this record's access rules).
    document = File(description="Document", public=False)
    # What signing PRODUCED — the sealed file, its hash, when it completed — belongs to
    # this request alone. Duplicate copies the document and its layout, never these: a
    # copy carrying them would present an unsigned draft as already sealed.
    signed_document = File(description="Signed Document", public=False, clone=False)

    signing_mode = Selection(
        choices=["All at once", "In order"],
        default="All at once",
        description="Signing Order",
    )
    expiration_date = Date(description="Expires On")
    message = Text(description="Message to Signers")

    is_template = Boolean(default=False, description="Is Template", index=True)

    page_count = Integer(default=0, description="Pages")
    document_hash = Char(max_length=64, description="Document Hash")
    signed_hash = Char(max_length=64, description="Signed Hash", clone=False)
    sealed = Boolean(default=False, description="Digitally Sealed", clone=False)
    completed_date = Datetime(description="Completed", clone=False)

    fields = OneToMany("SignatureField", related_name="request", clone=True)
    roles = OneToMany("SignatureRole", related_name="request", clone=True)
    signers = OneToMany("SignatureSigner", related_name="request")
    # Append-only audit trail (see SignatureLog): the form shows it, nobody adds to it.
    logs = OneToMany("SignatureLog", related_name="request", readonly=True)
    logs = OneToMany("SignatureLog", related_name="request")

    signer_count = Integer(calculate="_compute_signer_stats", store=True, description="Signers")
    signed_count = Integer(calculate="_compute_signer_stats", store=True, description="Signed")
    progress = Float(calculate="_compute_signer_stats", store=True, description="Progress")

    @Model.calculate("signers", "signers__state")
    async def _compute_signer_stats(self):
        for record in self:
            signers = record.signers or []
            total = len(signers)
            signed = sum(1 for s in signers if s.state == "Signed")
            record.signer_count = total
            record.signed_count = signed
            record.progress = (signed / total * 100.0) if total else 0.0

    # ------------------------------------------------------------------ create
    async def create(cls, records):
        # `signature_request.py`: numbering comes from `_numbering`.
        result = await super().create(records)
        for req in result:
            await req._refresh_document_meta()
            if not req.is_template:
                await req._apply_default_expiration()
                await req._log("Created", actor=cls._actor_name())
        return result

    async def _apply_default_expiration(self):
        """A request created without an expiry date gets the company's Default Validity —
        a DEFAULT, so a date the caller chose stands. 0 days means requests never expire."""
        if self.expiration_date:
            return
        days = await get_model("Configuration").get_config(
            "esignature_default_expiration_days", self.company_id)
        if days and days > 0:
            await self.update(expiration_date=await company_today(self.company_id) + timedelta(days=days))

    async def _refresh_document_meta(self):
        """Cache the source PDF's page count + hash (used by the editor and the cert).

        Also the server-side guard that the upload really is a PDF — the whole
        overlay/stamp pipeline assumes it, and the frontend `accept` filter can be
        bypassed via the API."""
        src = await _attachment_bytes(self.document)
        if not src:
            return
        try:
            page_count = len(ov.page_sizes(src))
        except Exception:
            raise UserError(t("The uploaded document must be a valid PDF."))
        await self.update(page_count=page_count, document_hash=hashlib.sha256(src).hexdigest())

    # -------------------------------------------------------------- validation
    async def _validate_ready_to_send(self):
        await self.fetch_related("fields", "signers", "roles")
        if not self.document:
            raise UserError(t("Upload a document before sending it for signature."))
        if not self.signers:
            raise UserError(t("Add at least one signer."))
        if not self.fields:
            raise UserError(t("Place at least one field on the document."))
        for signer in self.signers:
            if not signer.email:
                raise UserError(t("Signer '{name}' has no email address.", name=signer.name))
        # A signer fills one of THIS document's roles; one on another document's role gets
        # no fields on the signing page, and leaves this document's role unfilled.
        own_role_ids = {r.id for r in self.roles or []}
        for signer in self.signers:
            if signer.role_id and signer.role_id not in own_role_ids:
                raise UserError(t(
                    "Signer '{name}' has a role from another document. On the Signers tab, "
                    "set their Role to one of this document's roles.",
                    name=signer.name,
                ))
        # Every role that carries a required field must have a signer to fill it.
        signer_role_ids = {s.role_id for s in self.signers if s.role_id}
        for f in self.fields:
            if f.required and f.role_id and f.role_id not in signer_role_ids:
                await f.fetch_related("role")
                role_name = f.role.name if f.role else "?"
                raise UserError(t(
                    "The role '{role}' has fields to fill but no signer. On the Signers tab, "
                    "set a signer's Role to '{role}'.",
                    role=role_name,
                ))

    # ----------------------------------------------------------------- prepare
    async def action_prepare(self):
        """Open the drag-and-drop field editor (a server-rendered Preact page).
        The editor can't be a backend widget — the React app ships compiled — so
        it lives at its own URL and both preparing and signing reuse it."""
        await self.fetch_related("fields")
        if not self.document:
            raise UserError(t("Upload a document first, then prepare its fields."))
        return {"type": "url", "url": f"/sign/prepare/{self.id}", "target": "self"}

    # -------------------------------------------------------------------- send
    async def action_send(self):
        """Draft → Sent. Issue signer tokens, email the first eligible signer(s)."""
        if self.state not in ("Draft",):
            raise UserError(t("Only a draft request can be sent."))
        await self._validate_ready_to_send()
        await self.update(state="Sent")
        await self._log("Sent", actor=self._actor_name())
        # Sequential: only the lowest signing_order goes out first. Parallel: all.
        await self.fetch_related("signers")
        signers = sorted(self.signers, key=lambda s: s.signing_order)
        if self.signing_mode == "In order":
            first_order = signers[0].signing_order if signers else None
            active = [s for s in signers if s.signing_order == first_order]
        else:
            active = signers
        for signer in active:
            await signer.update(state="Sent", sent_at=_utcnow())
            await self._notify_signer(signer)
        return self._toast(t_plural("Sent to {count} signer.", "Sent to {count} signers.", count=len(active)))

    async def _notify_signer(self, signer):
        """Email one signer their unique signing link."""
        EmailMessage = get_model("Message")
        base = (await get_param("base_url")) or ""
        link = f"{base}/sign/{signer.access_token}"
        subject = t("Signature requested: {doc}", doc=self.name)
        intro = (self.message or "").strip()
        body = (
            # The sender's note and the document's name are text, escaped into this HTML.
            (f"<p>{html_escape(intro)}</p>" if intro else "")
            + t("<p>You have a document to sign: <strong>{doc}</strong>.</p>", doc=html_escape(self.name or ""))
            + f'<p><a href="{link}">{t("Review &amp; Sign")}</a></p>'
        )
        env = env_ctx.get()
        # Not caught: the sender is about to be told "Sent to N signers", and a signer whose
        # invitation never went out has no other way to find the link. A failure here undoes
        # the send (or the reminder) and says why; the hand-off to the next signer, which runs
        # inside someone else's signature, handles it itself (_invite_next).
        await EmailMessage.queue_email(
            author=env.user,
            contact_emails=[signer.email],
            subject=subject,
            body=body,
            layout="Branded",
            company=self.company_id,
        )

    async def send_reminder(self, signer):
        await self._notify_signer(signer)
        await signer.update(reminded_at=_utcnow())
        await self._log("Reminded", signer=signer, actor=self._actor_name())

    async def action_remind_all(self):
        """Re-email every signer who hasn't yet signed."""
        if self.state not in ("Sent", "Partially Signed"):
            raise UserError(t("Reminders can only be sent while a request is out for signature."))
        await self.fetch_related("signers")
        pending = [s for s in (self.signers or []) if s.state not in ("Signed", "Declined")]
        for signer in pending:
            await self.send_reminder(signer)
        return self._toast(
            t_plural("Reminded {count} signer.", "Reminded {count} signers.", count=len(pending))
        )

    # ---------------------------------------------------------------- signing
    async def record_view(self, signer, ip=None):
        """A signer opened their signing page — capture first-view for the trail."""
        if signer.state in ("Sent",):
            await signer.update(state="Viewed", viewed_at=_utcnow())
        if not any(l.event == "Viewed" and l.signer_id == signer.id for l in (await self._logs())):
            await self._log("Viewed", signer=signer, ip=ip, actor=signer.name)

    def _signer_is_active(self, signer, signers):
        """In sequential mode a signer may only sign once every lower-order signer
        has signed. In parallel mode everyone is always active."""
        if self.signing_mode != "In order":
            return True
        for other in signers:
            if other.signing_order < signer.signing_order and other.state != "Signed":
                return False
        return True

    # -------------------------------------------------------------------- OTP
    async def send_otp(self, signer):
        """Email a 6-digit one-time code to a signer, valid 10 minutes. The code
        lives in the module's short-lived key/value store, not the database.

        Rate-limited per signing link: the route is public, and every call is an email to
        the signer's inbox. A fresh code also resets the wrong-guess count, which is safe
        only because the number of codes is itself bounded."""
        env = env_ctx.get()
        store = env.valstore("esignature")
        token = signer.access_token
        if await store.hit(f"otp_sends:{token}", OTP_MAX_SENDS, OTP_SEND_WINDOW):
            raise UserError(t(
                "Too many verification codes have been requested for this link. "
                "Try again later."
            ))
        code = f"{secrets.randbelow(1000000):06d}"
        await store.set(f"otp:{token}", code, ttl=OTP_TTL)
        await store.delete(f"otp_fail:{token}")
        EmailMessage = get_model("Message")
        subject = t("Your verification code: {code}", code=code)
        body = t(
            "<p>Your one-time verification code to sign <strong>{doc}</strong> is:</p>"
            "<p style=\"font-size:26px;font-weight:700;letter-spacing:4px\">{code}</p>"
            "<p>This code expires in 10 minutes.</p>",
            doc=self.name, code=code,
        )
        # Not caught: the audit trail below records the code as sent, and the signer is told to
        # look for it — neither may happen for a code that never left. The route turns a
        # failure into a message the signer can act on.
        await EmailMessage.queue_email(
            author=await self._email_author(), contact_emails=[signer.email],
            subject=subject, body=body, layout="Branded", company=self.company_id)
        await self._log("Sent", signer=signer, actor="System", detail="Verification code sent")

    async def verify_otp(self, signer, code):
        """Return True (and mark the signer verified) if the code matches.

        A wrong guess is counted against the code; the fifth burns it, so a new code must
        be requested (and those are rate-limited in `send_otp`). The comparison is
        constant-time."""
        env = env_ctx.get()
        store = env.valstore("esignature")
        key = f"otp:{signer.access_token}"
        fail_key = f"otp_fail:{signer.access_token}"
        stored = await store.get(key)
        if stored is None:
            return False
        given = str(code or "").strip().encode()
        if hmac.compare_digest(str(stored).encode(), given):
            await signer.update(otp_verified=True, auth_method="Email OTP")
            await store.delete(key, fail_key)
            await self._log("Viewed", signer=signer, actor=signer.name, detail="Email verified (OTP)")
            return True
        # The Nth wrong guess burns the code: over N-1.
        if await store.hit(fail_key, OTP_MAX_ATTEMPTS - 1, OTP_TTL):
            await store.delete(key, fail_key)
        return False

    async def _email_author(self):
        """A User to send as — the current user, else the request owner, else any
        user (the public signing routes run elevated with no env.user)."""
        env = env_ctx.get()
        if env.user:
            return env.user
        User = get_model("User")
        if self.user:
            owner = await User.filter(id=self.user).first()
            if owner:
                return owner
        return await User.filter().first()

    async def submit_signature(self, signer, field_values, ip=None, typed_name=None,
                               user_agent=None, consent_text=None):
        """Apply one signer's field values and advance the workflow.

        `field_values`: {signature_field_id: value} where value is a base64 PNG
        (Signature/Initials), a string (Text/Date), or a bool (Checkbox)."""
        if self.state not in ("Sent", "Partially Signed"):
            raise UserError(t("This document is not open for signing."))
        if signer.state == "Signed":
            raise UserError(t("You have already signed this document."))
        Configuration = get_model("Configuration")
        if await Configuration.get_config("esignature_require_otp", self.company_id) and not signer.otp_verified:
            raise UserError(t("Please verify the code sent to your email before signing."))
        await self.fetch_related("fields", "signers")
        signers = sorted(self.signers, key=lambda s: s.signing_order)
        if not self._signer_is_active(signer, signers):
            raise UserError(t("It is not your turn to sign yet."))

        my_fields = [f for f in self.fields if f.role_id == signer.role_id]
        SignatureField = get_model("SignatureField")
        for f in my_fields:
            raw = field_values.get(str(f.id), field_values.get(f.id))
            if f.field_type in ("Signature", "Initials"):
                png = raw
                if not png and typed_name:
                    png = base64.b64encode(ov.render_signature_text(typed_name)).decode()
                if not png:
                    if f.required:
                        raise UserError(t("A required signature is missing."))
                    continue
                Attachment = get_model("Attachment")
                with elevate():
                    att_id = await Attachment.create_from_file(
                        png if isinstance(png, str) else base64.b64encode(png).decode(),
                        f"signature_{signer.id}_{f.id}.png",
                        model="SignatureField",
                        record=f.id,
                        field="value_signature",
                        # Private: a signer's signature image is served only through a
                        # short-lived signed URL minted on the token-checked signing page.
                        is_public=False,
                    )
                await f.update(value_signature=att_id, filled=True)
            elif f.field_type == "Checkbox":
                await f.update(value_checked=bool(raw), filled=True)
                if f.required and not raw:
                    raise UserError(t("A required checkbox is not ticked."))
            else:  # Text, Date
                text = "" if raw is None else str(raw)
                if f.required and not text.strip():
                    raise UserError(t("A required field is empty."))
                await f.update(value_text=text, filled=True)

        await signer.update(
            state="Signed", signed_at=_utcnow(), signed_ip=ip,
            user_agent=(user_agent or "")[:512],
            consent_text=consent_text,
            consented_at=_utcnow(),
            auth_method="Email OTP" if signer.otp_verified else "Email link",
        )
        await self._log("Signed", signer=signer, ip=ip, actor=signer.name)

        # Advance: everyone signed → complete; else mark partial and, if
        # sequential, invite the next order.
        await self.fetch_related("signers")
        remaining = [s for s in self.signers if s.state not in ("Signed", "Declined")]
        if not remaining:
            await self.complete()
        else:
            if self.state == "Sent":
                await self.update(state="Partially Signed")
            if self.signing_mode == "In order":
                next_order = min(s.signing_order for s in remaining)
                for s in remaining:
                    if s.signing_order == next_order and s.state == "Pending":
                        await s.update(state="Sent", sent_at=_utcnow())
                        await self._invite_next(s)

    async def _invite_next(self, signer):
        """Email the next signer in an ordered request. This runs inside the PREVIOUS signer's
        submission, whose signature must stand whatever the mail does — so a failure is
        isolated, and written on the request where its owner sees it, instead of being lost."""
        try:
            async with savepoint():
                await self._notify_signer(signer)
        except Exception as exc:
            logger.exception("Signature invite email failed for %s", signer.email)
            env = env_ctx.get()
            await get_model("Message").create_message(
                body=t(
                    "{signer} is next to sign, but their invitation email could not be sent "
                    "({error}). Send them a reminder once mail is working.",
                    signer=signer.name or signer.email, error=str(exc)[:300],
                ),
                subject=t("Invitation not sent"),
                author=env.user.contact if env.user else None,
                message_type="Note",
                model="SignatureRequest",
                document=self.id,
                contacts=[],
                attachments=[],
            )

    async def decline(self, signer, reason=None, ip=None):
        """A signer refuses to sign. Only while the request is still out for signature,
        and only by a signer who has not already signed (or declined) — a completed,
        cancelled or expired request is final."""
        if self.state not in ("Sent", "Partially Signed"):
            raise UserError(t("This document is no longer open for signing."))
        if signer.request_id != self.id:
            raise AccessError(t("This signing link is invalid or has expired."))
        if signer.state == "Signed":
            raise UserError(t("You have already signed this document."))
        if signer.state == "Declined":
            raise UserError(t("You have already declined this document."))
        await signer.update(state="Declined", decline_reason=reason)
        await self.update(state="Declined")
        await self._log("Declined", signer=signer, ip=ip, actor=signer.name, detail=(reason or "")[:255])

    # ------------------------------------------------------------- completion
    async def complete(self):
        """Stamp every field onto the original PDF, append the certificate, and
        store the flattened result. Idempotent-safe: only runs from an open state."""
        if self.state == "Completed":
            return
        await self.fetch_related("fields", "signers")
        src = await _attachment_bytes(self.document)
        if not src:
            raise InternalError("Source document bytes are missing for %s" % self.code)

        overlay_fields = []
        for f in self.fields:
            entry = {
                "page": f.page,
                "type": f.field_type,
                "x": f.pos_x, "y": f.pos_y, "w": f.width, "h": f.height,
                "value": None, "image": None,
            }
            if f.field_type in ("Signature", "Initials"):
                entry["image"] = await _attachment_bytes(f.value_signature)
            elif f.field_type == "Checkbox":
                entry["value"] = f.value_checked
            else:
                entry["value"] = f.value_text
            overlay_fields.append(entry)

        signed = ov.stamp(src, overlay_fields)
        completed_at = _utcnow()

        # Load the seal signer up-front so the certificate can state accurately
        # whether the finished document is cryptographically sealed.
        signer = None
        try:
            from ._signing import get_signer
            # The filestore id, not the database name — see `_signing_dir`. Resolved here
            # because this is the async caller; `get_signer` is synchronous.
            signer = get_signer(
                env_ctx.get().db_name,
                org_name=await self._company_name(),
                store_id=await env_ctx.get().filestore_id(),
            )
        except Exception:
            logger.exception("Could not load signing certificate for %s", self.code)

        cert = build_certificate(await self._certificate_data(completed_at, sealed=bool(signer)))
        final = ov.append_pdf(signed, cert)

        # PAdES seal the finished document so it is self-verifying + tamper-evident.
        # Best-effort: a signing failure must not lose an otherwise-complete signing.
        sealed_ok = False
        if signer is not None:
            try:
                from ._signing import seal_pdf
                final = await seal_pdf(final, signer, reason=f"Signed via Fullfinity Sign — {self.code or self.name}")
                sealed_ok = True
            except Exception:
                logger.exception("PAdES sealing failed for %s; storing unsealed", self.code)

        att_id = await _store_pdf(final, f"{self.code or self.name}-signed.pdf", self.id, "signed_document")
        await self.update(
            state="Completed",
            signed_document=att_id,
            signed_hash=hashlib.sha256(final).hexdigest(),
            sealed=sealed_ok,
            completed_date=completed_at,
        )
        await self._log("Completed", actor=self._actor_name())
        await self._notify_completion()

    async def _company_name(self):
        if not self.company_id:
            return "Fullfinity"
        company = await get_model("Company").filter(id=self.company_id).first()
        return company.name if company else "Fullfinity"

    async def _certificate_data(self, completed_at, sealed=False):
        await self.fetch_related("signers", "fields")
        signers = []
        for s in sorted(self.signers, key=lambda x: x.signing_order):
            await s.fetch_related("role")
            # The signer's drawn/typed signature image = the value of a Signature
            # field for their role. Read its bytes for the cert thumbnail.
            sig_png = None
            for f in (self.fields or []):
                if f.role_id == s.role_id and f.field_type in ("Signature", "Initials") and f.value_signature:
                    sig_png = await _attachment_bytes(f.value_signature)
                    if sig_png:
                        break
            signers.append({
                "name": s.name, "email": s.email,
                "role": s.role.name if s.role else "",
                "signed_at": _fmt(s.signed_at), "ip": s.signed_ip or "",
                "status": s.state,
                "auth_method": s.auth_method or "Email link",
                "consented": bool(s.consent_text) if s.state == "Signed" else False,
                "user_agent": (s.user_agent or "")[:110],
                "signature_png": sig_png,
            })
        events = []
        for l in await self._logs():
            events.append({
                "timestamp": _fmt(l.timestamp), "event": l.event,
                "actor": l.actor or "", "detail": l.detail or "",
            })
        return {
            "reference": self.code or "", "title": self.name,
            "document_hash": self.document_hash or "",
            "signed_hash": "(this document)",
            "completed_at": _fmt(completed_at),
            "signers": signers, "events": events, "sealed": sealed,
        }

    async def _notify_completion(self):
        """Email the finished document to the sender and every signer.

        The signed document is private, so there is no one link for everybody: each
        signer gets their own token-checked `/sign/<token>/document` link, and the sender
        the request in the app (where its access rules apply)."""
        EmailMessage = get_model("Message")
        base = (await get_param("base_url")) or ""
        await self.fetch_related("signers", "user")
        subject = t("Completed: {doc}", doc=self.name)

        def _body(link):
            return t(
                "<p>All parties have signed <strong>{doc}</strong>.</p>"
                '<p><a href="{link}">{label}</a></p>',
                doc=self.name, link=link, label=t("Download signed document"),
            )

        messages = []
        signer_emails = set()
        for s in self.signers or []:
            if s.email and s.access_token:
                signer_emails.add(s.email)
                messages.append((s.email, _body(f"{base}/sign/{s.access_token}/document")))
        if self.user and self.user.email and self.user.email not in signer_emails:
            record_link = f"{base}/app/esignature_root_menu/signature_request_action/{self.id}"
            messages.append((self.user.email, _body(record_link)))
        env = env_ctx.get()
        for email, body in messages:
            try:
                async with savepoint():
                    await EmailMessage.queue_email(
                        author=env.user, contact_emails=[email],
                        subject=subject, body=body, layout="Branded", company=self.company_id,
                    )
            except Exception:
                logger.exception("Signature completion email failed for %s", self.code)

    # ------------------------------------------------------------ housekeeping
    async def action_cancel(self):
        if self.state == "Completed":
            raise UserError(t("A completed request cannot be cancelled."))
        await self.update(state="Cancelled")
        return self._toast(t("Request cancelled."))

    async def action_reset_to_draft(self):
        if self.state == "Completed":
            raise UserError(t("A completed request cannot be reopened."))
        await self.update(state="Draft")

    async def action_save_as_template(self):
        """Clone this request's layout (document + roles + fields) into a reusable
        template — signers and captured values are dropped, state reset."""
        clone = await self._clone(as_template=True)
        # A resolved action payload: a bare {type: "action", …} descriptor is not something
        # the client can act on, so this used to end in a blank success toast with the new
        # template never opening. The clone is a template, so it opens through Templates.
        return await get_action(identifier="signature_template_action", record_id=clone.id)

    async def action_use_template(self):
        """Instantiate a fresh Draft request from this template's layout."""
        clone = await self._clone(as_template=False)
        return await get_action(identifier="signature_request_action", record_id=clone.id)

    async def _clone(self, as_template):
        await self.fetch_related("roles", "fields")
        new = (await get_model("SignatureRequest").create(
            name=self.name,
            document=self.document,
            signing_mode=self.signing_mode,
            message=self.message,
            company=self.company_id,
            is_template=as_template,
            state="Draft",
        ))[0]
        # Recreate roles, keeping an old→new id map so fields re-point correctly.
        role_map = {}
        SignatureRole = get_model("SignatureRole")
        for r in sorted(self.roles, key=lambda x: x.sequence):
            nr = (await SignatureRole.create(
                request=new.id, name=r.name, sequence=r.sequence, color=r.color))[0]
            role_map[r.id] = nr.id
        SignatureField = get_model("SignatureField")
        for f in self.fields:
            await SignatureField.create(
                request=new.id, role=role_map.get(f.role_id), field_type=f.field_type,
                page=f.page, pos_x=f.pos_x, pos_y=f.pos_y, width=f.width, height=f.height,
                required=f.required, label=f.label,
            )
        return new

    async def cron_expire(cls):
        """Expire any sent-but-unfinished request past its expiration date."""
        # Each request is judged on its own company's day.
        stale = await cls.filter(
            Q(state__in=["Sent", "Partially Signed"]) & Q(expiration_date__lt=D("today")) & ~Q(expiration_date=None)
        ).all()
        for req in stale:
            try:
                async with savepoint():
                    await req.update(state="Expired")
                    # Its own event: an expiry logged as "Declined" told the audit trail a
                    # signer had refused a document nobody refused.
                    await req._log("Expired", actor="System")
            except Exception:
                logger.exception("Failed to expire signature request %s", req.code)

    async def cron_remind(cls):
        """Re-email every signer who has their link but hasn't signed, once the company's
        Reminder Cadence has passed since they were last emailed (invited or reminded).
        A cadence of 0 turns automatic reminders off. A failed email is logged and
        retried on the next run; it never stops the other reminders."""
        Configuration = get_model("Configuration")
        now = _utcnow()
        open_requests = await cls.filter(
            Q(state__in=["Sent", "Partially Signed"]) & Q(is_template=False)
        ).prefetch_related("signers").all()
        cadence = {}
        for req in open_requests:
            if req.company_id not in cadence:
                cadence[req.company_id] = await Configuration.get_config(
                    "esignature_reminder_days", req.company_id)
            days = cadence[req.company_id]
            if not days or days <= 0:
                continue
            for signer in req.signers or []:
                # Pending signers of an ordered request have not been invited yet.
                if signer.state not in ("Sent", "Viewed"):
                    continue
                last = signer.reminded_at or signer.sent_at
                if last and last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if last and now - last < timedelta(days=days):
                    continue
                try:
                    async with savepoint():
                        await req.send_reminder(signer)
                except Exception:
                    logger.exception("Signature reminder failed for %s on %s", signer.email, req.code)

    # -------------------------------------------------------------- utilities
    async def _logs(self):
        await self.fetch_related("logs")
        return sorted(self.logs or [], key=lambda l: l.id)

    async def _log(self, event, signer=None, ip=None, actor=None, detail=None):
        SignatureLog = get_model("SignatureLog")
        await SignatureLog.create(
            request=self.id, event=event,
            signer=signer.id if signer else None,
            ip=ip, actor=actor, detail=detail,
        )

    @staticmethod
    def _actor_name():
        try:
            user = env_ctx.get().user
            return user.name if user else "System"
        except Exception:
            return "System"

    @staticmethod
    def _toast(message):
        return {"type": "notify", "color": "green", "message": message, "reload": True}
