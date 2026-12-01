# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""PDF overlay engine — the one non-trivial seam of the Sign app.

Fields are authored in the browser by dragging a box over a rendered page image,
so they are stored as **fractions of the page** (x, y, w, h ∈ [0, 1]) with the
origin at the TOP-LEFT — exactly how a CSS-positioned overlay div is expressed.
PyMuPDF's Page methods use that same top-left page coordinate system (y grows
downward), so stamping just scales each fraction by the page's point size — no Y
flip. Keeping the stored coordinate normalized (not pixels/points) makes it
resolution- and zoom-independent: the same field lands identically whether the
editor rendered the page at 72 or 200 DPI.

This module is deliberately framework-free (pure PyMuPDF) so it is trivially
unit-testable and has no ORM/env coupling. The model layer feeds it bytes and
plain dicts and stores whatever bytes it returns as an Attachment.
"""
import fitz  # PyMuPDF

# Field types the engine knows how to stamp. Human-readable per the Selection
# convention (these strings are the stored values AND the dropdown labels).
FIELD_TYPES = ["Signature", "Initials", "Text", "Date", "Checkbox"]

# DPI used to rasterize pages for the placement/signing editor. High enough to
# read fine print, low enough to keep the PNG light for the portal.
EDITOR_DPI = 120


def page_sizes(pdf_bytes):
    """Return [(width_pt, height_pt), ...] per page — the editor needs the
    aspect ratio to size each page image and keep overlay boxes proportional."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        return [(p.rect.width, p.rect.height) for p in doc]
    finally:
        doc.close()


def rasterize_pages(pdf_bytes, dpi=EDITOR_DPI):
    """One PNG (bytes) per page, for the editor to overlay field boxes onto."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        return [doc[pno].get_pixmap(dpi=dpi).tobytes("png") for pno in range(doc.page_count)]
    finally:
        doc.close()


def _frac_rect_to_pdf(page, x, y, w, h):
    """(x, y, w, h) as top-left page fractions → a fitz.Rect in page space.

    No Y flip: PyMuPDF's Page coordinate system already has its origin at the
    TOP-LEFT with y increasing downward — the very convention the browser editor
    uses when it records a box as a fraction of the page. So the fraction maps
    straight through. (PDF's *native* user space is bottom-left, but every
    `page.insert_*` method takes top-left page coordinates, which is what we use.)"""
    pw, ph = page.rect.width, page.rect.height
    return fitz.Rect(x * pw, y * ph, (x + w) * pw, (y + h) * ph)


def _fit_textbox(page, rect, text):
    """Draw `text` inside `rect`, shrinking the font until it fits. `insert_textbox`
    renders NOTHING (returns a negative overflow) when the line-height exceeds the
    box, so a naive fixed size silently drops a signer's typed value — we retry
    smaller until it renders, guaranteeing the value always lands."""
    fontsize = min(12.0, rect.height * 0.7)
    while fontsize >= 5.0:
        overflow = page.insert_textbox(rect, text, fontsize=fontsize, fontname="helv",
                                       color=(0, 0, 0), align=0)
        if overflow >= 0:
            return
        fontsize -= 0.5
    # Last resort: baseline-anchored single glyph run (no fit check, may clip).
    page.insert_text((rect.x0 + 1, rect.y1 - 2), text, fontsize=5, fontname="helv", color=(0, 0, 0))


def stamp(pdf_bytes, fields):
    """Composite filled field values onto the ORIGINAL pdf; return flattened bytes.

    `fields`: iterable of dicts with keys:
        page:int, type:str (one of FIELD_TYPES),
        x,y,w,h: floats in [0,1] (top-left fractions),
        value: str | bool | None  (Text/Date text, Checkbox truthiness),
        image: bytes | None       (PNG for Signature/Initials).

    The source is never mutated — a fresh document is opened from bytes and the
    returned bytes are a new, flattened PDF. Fields whose page is out of range
    are skipped defensively rather than raising, so one stray coordinate can't
    void an otherwise-complete signing.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        for f in fields:
            pno = f["page"]
            if pno < 0 or pno >= doc.page_count:
                continue
            page = doc[pno]
            rect = _frac_rect_to_pdf(page, f["x"], f["y"], f["w"], f["h"])
            ftype = f["type"]
            if ftype in ("Signature", "Initials"):
                img = f.get("image")
                if img:
                    page.insert_image(rect, stream=img, keep_proportion=True)
            elif ftype == "Checkbox":
                if f.get("value"):
                    page.draw_line(rect.tl, rect.br, color=(0, 0, 0), width=1.4)
                    page.draw_line((rect.x0, rect.y1), (rect.x1, rect.y0), color=(0, 0, 0), width=1.4)
            else:  # Text, Date
                text = "" if f.get("value") is None else str(f["value"])
                if text:
                    _fit_textbox(page, rect, text)
        return doc.tobytes(deflate=True, garbage=3)
    finally:
        doc.close()


def append_pdf(base_bytes, extra_bytes):
    """Append every page of `extra_bytes` after `base_bytes` (e.g. bolt the
    completion certificate onto the end of the signed document). Returns bytes."""
    base = fitz.open(stream=base_bytes, filetype="pdf")
    extra = fitz.open(stream=extra_bytes, filetype="pdf")
    try:
        base.insert_pdf(extra)
        return base.tobytes(deflate=True, garbage=3)
    finally:
        base.close()
        extra.close()


def render_signature_text(text, w=620, h=170, color=(0.06, 0.12, 0.45)):
    """Fallback 'typed signature' → transparent PNG, for signers who type rather
    than draw. A drawn-canvas signature arrives as a PNG already and skips this.

    Shrinks the font until the (possibly long) name fits — `insert_textbox`
    renders NOTHING when the text overflows, which would silently produce a blank
    signature for a long name."""
    doc = fitz.open()
    try:
        pg = doc.new_page(width=w, height=h)
        rect = fitz.Rect(12, 12, w - 12, h - 12)
        fontsize = 64.0
        while fontsize >= 14.0:
            if pg.insert_textbox(rect, text or "", fontsize=fontsize, fontname="heit",
                                 color=color, align=1) >= 0:
                break
            fontsize -= 3.0
        return pg.get_pixmap(alpha=True).tobytes("png")
    finally:
        doc.close()
