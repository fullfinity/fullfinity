# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Completion-certificate builder — the legal audit trail bolted onto every
finished document. Rendered with PyMuPDF (same library as the overlay engine) so
the whole PDF pipeline stays single-dependency and has no WeasyPrint paper-format
coupling. Takes plain data (no ORM/env) and returns PDF bytes.
"""
import fitz

_INK = (0.10, 0.10, 0.12)
_MUTED = (0.42, 0.44, 0.48)
_RULE = (0.85, 0.86, 0.88)
_ACCENT = (0.06, 0.12, 0.45)


def build_certificate(data):
    """`data` shape:
        {
          "reference": "SIGN-0001",
          "title": "Mutual NDA",
          "document_hash": "<sha256 hex>",
          "signed_hash": "<sha256 hex>",
          "completed_at": "2026-07-11 14:32 UTC",
          "signers": [
            {"name","email","role","signed_at","ip","status"}, ...
          ],
          "events": [
            {"timestamp","event","actor","detail"}, ...
          ],
        }
    Returns single-/multi-page PDF bytes (paginates the event log if long)."""
    doc = fitz.open()
    page = doc.new_page()  # A4 default 595 x 842
    m = 56
    w = page.rect.width
    y = m

    def text(x, yy, s, size=10, font="helv", color=_INK):
        page.insert_text((x, yy), s, fontsize=size, fontname=font, color=color)

    def rule(yy):
        page.draw_line((m, yy), (w - m, yy), color=_RULE, width=0.7)

    # Header
    text(m, y, "Certificate of Completion", size=20, font="hebo", color=_ACCENT)
    y += 16
    text(m, y, "Electronic signature audit trail", size=10, color=_MUTED)
    y += 22
    rule(y)
    y += 26

    # Document identity
    text(m, y, "DOCUMENT", size=8, font="hebo", color=_MUTED)
    y += 16
    text(m, y, data.get("title", ""), size=13, font="hebo")
    y += 16
    text(m, y, f"Reference  {data.get('reference', '')}", size=10, color=_MUTED)
    y += 14
    text(m, y, f"Completed  {data.get('completed_at', '')}", size=10, color=_MUTED)
    y += 22

    # Integrity hashes (monospaced-ish via courier)
    text(m, y, "DOCUMENT INTEGRITY (SHA-256)", size=8, font="hebo", color=_MUTED)
    y += 15
    text(m, y, f"Original  {data.get('document_hash', '')}", size=8, font="cour", color=_INK)
    y += 12
    text(m, y, f"Signed    {data.get('signed_hash', '')}", size=8, font="cour", color=_INK)
    y += 16
    if data.get("sealed"):
        text(m, y, "Sealed with a PAdES digital signature — any modification invalidates it.",
             size=8.5, color=_ACCENT)
        y += 14
    y += 8
    rule(y)
    y += 24

    # Signers
    text(m, y, "SIGNERS", size=8, font="hebo", color=_MUTED)
    y += 18
    for s in data.get("signers", []):
        block_top = y
        text(m, y, s.get("name", ""), size=11, font="hebo")
        role = s.get("role") or ""
        if role:
            text(m + 210, y, role, size=9, color=_MUTED)
        status = s.get("status", "")
        text(w - m - 60, y, status, size=9, font="hebo",
             color=_ACCENT if status == "Signed" else _MUTED)
        y += 14
        text(m, y, s.get("email", ""), size=9, color=_MUTED)
        y += 13
        meta = []
        if s.get("signed_at"):
            meta.append(f"Signed {s['signed_at']}")
        if s.get("ip"):
            meta.append(f"IP {s['ip']}")
        if meta:
            text(m, y, "   ".join(meta), size=8, color=_MUTED)
            y += 12
        # Authentication method + consent record
        auth = s.get("auth_method") or "Email link"
        authline = f"Authentication: {auth}"
        if s.get("consented"):
            authline += "   ·   consent to electronic signature accepted"
        text(m, y, authline, size=8, color=_MUTED)
        y += 12
        ua = s.get("user_agent")
        if ua:
            text(m, y, ua, size=7.5, color=_MUTED)
            y += 12
        # Signature image, top-right of the block (below the status label).
        png = s.get("signature_png")
        if png:
            try:
                page.insert_image(fitz.Rect(w - m - 160, block_top + 16, w - m, block_top + 52),
                                  stream=png, keep_proportion=True)
            except Exception:
                pass
        y = max(y, block_top + 58) + 6
        if y > page.rect.height - m - 60:
            page = doc.new_page()
            y = m

    # Event log
    y += 4
    rule(y)
    y += 22
    text(m, y, "ACTIVITY LOG", size=8, font="hebo", color=_MUTED)
    y += 16
    for ev in data.get("events", []):
        if y > page.rect.height - m - 20:
            page = doc.new_page()
            y = m
        line = f"{ev.get('timestamp', '')}   {ev.get('event', '')}"
        actor = ev.get("actor")
        if actor:
            line += f" — {actor}"
        text(m, y, line, size=8.5, color=_INK)
        detail = ev.get("detail")
        if detail:
            text(m + 320, y, detail, size=8, color=_MUTED)
        y += 14

    return doc.tobytes(deflate=True, garbage=3)
