# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Sign app tests.

Two layers:
  • Pure overlay-engine tests (no DB) that pin the two coordinate/rendering
    invariants the app depends on — both were real bugs caught in review:
      1. NO Y-flip: a field placed at page-fraction y stamps at y from the TOP
         (PyMuPDF page space is top-left, like the browser editor).
      2. Text/typed-signature always renders — the font shrinks to fit so a long
         value never silently produces a blank stamp (insert_textbox renders
         nothing on overflow).
  • A full-flow test: generate a PDF → place fields → send → sign every signer →
    assert a stamped, multi-page signed document + certificate + audit log.

Run:
    ./fullfinity-server -c config.yaml -db <db> test --module esignature
"""
import base64

import fitz

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, get_user_company

from fullfinity.enterprise.esignature.models import _pdf_overlay as ov
from fullfinity.enterprise.esignature.models._certificate import build_certificate


def _one_page_pdf(label, label_y_frac):
    """A PDF with `label` drawn at label_y_frac from the top (top-left origin)."""
    doc = fitz.open()
    page = doc.new_page()  # 595 x 842
    ph = page.rect.height
    page.insert_text((72, label_y_frac * ph), label, fontsize=11, fontname="helv")
    return doc.tobytes(), page.rect.width, ph


class OverlayEngineTest(TestCase):
    """Pure PyMuPDF — no DB, no ORM."""

    def test_no_y_flip_places_field_at_top_fraction(self):
        # A field at y=0.80 must land ~80% down from the TOP, not 20%.
        src, pw, ph = _one_page_pdf("ANCHOR", 0.80)
        stamped = ov.stamp(src, [{
            "page": 0, "type": "Text", "x": 0.15, "y": 0.80, "w": 0.3, "h": 0.03,
            "value": "STAMPED", "image": None,
        }])
        doc = fitz.open(stream=stamped, filetype="pdf")
        words = [w for w in doc[0].get_text("words") if w[4] == "STAMPED"]
        assert words, "stamped text not found in output"
        y_top = words[0][1] / ph
        assert 0.76 < y_top < 0.86, f"expected ~0.80 from top, got {y_top:.3f} (Y-flip regression)"

    def test_long_typed_signature_is_not_blank(self):
        # The overflow bug: a long name at a fixed font size renders nothing.
        png = ov.render_signature_text("Aurora Consulting Group International Holdings")
        pix = fitz.Pixmap(png)
        # Count pixels with any alpha — a blank render would be ~0.
        alpha_on = 0
        n = pix.width * pix.height
        samples = pix.samples
        stride = pix.n  # includes alpha channel
        for i in range(0, len(samples), stride):
            if samples[i + stride - 1] > 0:
                alpha_on += 1
                if alpha_on > 50:
                    break
        assert alpha_on > 50, "long typed signature rendered blank (fit regression)"

    def test_checkbox_and_signature_image_stamp(self):
        src, pw, ph = _one_page_pdf("X", 0.5)
        sig = ov.render_signature_text("Jane Doe")
        stamped = ov.stamp(src, [
            {"page": 0, "type": "Signature", "x": 0.1, "y": 0.5, "w": 0.25, "h": 0.05, "image": sig, "value": None},
            {"page": 0, "type": "Checkbox", "x": 0.5, "y": 0.5, "w": 0.03, "h": 0.02, "value": True, "image": None},
        ])
        doc = fitz.open(stream=stamped, filetype="pdf")
        assert len(doc[0].get_images()) >= 1, "signature image not embedded"

    def test_append_certificate_adds_page(self):
        src, _, _ = _one_page_pdf("DOC", 0.5)
        cert = build_certificate({"title": "T", "reference": "SIGN-0001", "signers": [], "events": []})
        merged = ov.append_pdf(src, cert)
        assert fitz.open(stream=merged, filetype="pdf").page_count == 2


class SignFlowTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.company = await get_user_company(cls.env.user) if cls.env.user else None
        if cls.company is None:
            cls.company = await get_model("Company").filter().first()

    async def test_full_flow_completes_and_stamps(self):
        SignatureRequest = get_model("SignatureRequest")
        SignatureRole = get_model("SignatureRole")
        SignatureField = get_model("SignatureField")
        SignatureSigner = get_model("SignatureSigner")

        doc = fitz.open(); pg = doc.new_page()
        pg.insert_text((72, 700), "Signature:", fontsize=11, fontname="helv")
        b64 = "t.pdf;application/pdf;base64," + base64.b64encode(doc.tobytes()).decode()

        req = (await SignatureRequest.create(
            name="NDA Test", signing_mode="All at once", document=b64,
            company=self.company.id if self.company else None))[0]
        assert req.code and req.code.startswith("SIGN-"), "reference not assigned"
        assert req.page_count == 1, "page count not cached"
        assert req.document_hash, "document hash not computed"

        role = (await SignatureRole.create(request=req.id, name="Signer", sequence=1))[0]
        await SignatureField.create(request=req.id, role=role.id, field_type="Signature",
                                    page=0, pos_x=0.15, pos_y=0.83, width=0.24, height=0.045)
        await SignatureField.create(request=req.id, role=role.id, field_type="Date",
                                    page=0, pos_x=0.55, pos_y=0.83, width=0.2, height=0.03)
        signer = (await SignatureSigner.create(request=req.id, role=role.id,
                                               name="Test Signer", email="signer@test.example"))[0]
        assert signer.access_token, "signer token not generated"

        await req.action_send()
        req = await SignatureRequest.filter(id=req.id).first()
        assert req.state == "Sent", f"expected Sent, got {req.state}"

        await req.fetch_related("fields")
        values = {}
        for f in req.fields:
            if f.field_type == "Signature":
                values[str(f.id)] = base64.b64encode(ov.render_signature_text("Test Signer")).decode()
            else:
                values[str(f.id)] = "2026-07-11"
        await req.submit_signature(signer, values, ip="198.51.100.7")

        req = await SignatureRequest.filter(id=req.id).first()
        assert req.state == "Completed", f"expected Completed, got {req.state}"
        assert req.signed_document, "signed document not produced"
        assert req.signed_hash, "signed hash not computed"

        att = await get_model("Attachment").filter(id=req.signed_document).first()
        from fullfinity.engine.base import attachment_bytes
        pdf_bytes = await attachment_bytes(att)
        pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
        assert pdf.page_count == 2, "expected document + certificate"
        assert "Certificate of Completion" in pdf[1].get_text()

        await req.fetch_related("logs")
        events = {l.event for l in req.logs}
        assert {"Created", "Sent", "Signed", "Completed"} <= events, f"missing audit events: {events}"

        # The finished document is PAdES-sealed → self-verifying + tamper-evident.
        assert req.sealed, "completed document was not cryptographically sealed"
        await self._assert_seal_valid(pdf_bytes)

        # Duplicate makes a new DRAFT with the same document and layout — not a second
        # completed request (fullfinity/fullfinity#53: it failed on the copied reference).
        copy = await req.clone()
        assert copy.code and copy.code != req.code, f"copy kept reference {copy.code}"
        assert copy.state == "Draft", f"copy arrived {copy.state}"
        assert copy.document, "the document was not copied"
        assert not (copy.signed_document or copy.signed_hash or copy.sealed or copy.completed_date), \
            "the copy carried the original's signing result"
        await copy.fetch_related("fields", "signers")
        assert len(copy.fields) == 2, "the placed fields were not copied"
        assert not any(f.filled or f.value_text or f.value_signature for f in copy.fields), \
            "a copied field arrived already filled in"
        assert not copy.signers, "signers belong to the original request"

    async def _assert_seal_valid(self, data):
        import io
        from pathlib import Path
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.config import get_config
        from cryptography import x509 as cx
        from cryptography.hazmat.primitives import serialization
        from asn1crypto import x509 as ax
        from pyhanko.pdf_utils.reader import PdfFileReader
        from pyhanko.sign.validation import async_validate_pdf_signature
        from pyhanko_certvalidator import ValidationContext

        # Asked for the same way the signer resolves it, rather than rebuilt from the
        # database name: the keys are keyed by the filestore id so they survive a rename or a
        # restore, and hard-coding the name here would pin the bug this test would otherwise
        # be the first to notice.
        from fullfinity.enterprise.esignature.models._signing import _signing_dir

        cert_file = _signing_dir(
            env_ctx.get().db_name, await env_ctx.get().filestore_id()
        ) / "signing_cert.pem"
        acert = ax.Certificate.load(
            cx.load_pem_x509_certificate(cert_file.read_bytes()).public_bytes(serialization.Encoding.DER))
        vc = ValidationContext(trust_roots=[acert])

        sig = PdfFileReader(io.BytesIO(data)).embedded_signatures[0]
        status = await async_validate_pdf_signature(sig, vc)
        assert status.intact and status.valid, "PAdES seal did not validate on the untouched document"

        tampered = bytearray(data)
        tampered[len(tampered) // 3] ^= 0x55
        st2 = await async_validate_pdf_signature(
            PdfFileReader(io.BytesIO(bytes(tampered))).embedded_signatures[0], vc)
        assert not st2.intact, "a tampered document must fail the integrity check"

    async def test_send_requires_document_and_signer(self):
        SignatureRequest = get_model("SignatureRequest")
        from fullfinity.engine.base import UserError
        req = (await SignatureRequest.create(name="Empty", company=self.company.id if self.company else None))[0]
        raised = False
        try:
            await req.action_send()
        except UserError:
            raised = True
        assert raised, "action_send should reject a request with no document/signers"
