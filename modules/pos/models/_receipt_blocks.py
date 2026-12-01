# SPDX-License-Identifier: Apache-2.0
"""Receipt blocks — the localization/fiscal slot contract, server side.

The register ships as ONE compiled bundle, so a localization module cannot add a Portuguese
ATCUD line or a German TSE verification value by editing the receipt: there is no source for
it to edit. Instead ``PosSale._receipt_blocks()`` returns an ordered list of blocks, each
anchored to a named region of the slip, and every renderer draws them generically.

This module holds two things:

  - ``render_blocks_html`` — the EMAIL renderer. A receipt renders in four places (thermal
    ops, browser-print HTML, on-screen, email) and they must agree; three of them are the JS
    twin in ``app/src/components/PosRegister/receiptBlocks.jsx``. Both are pinned to
    ``receiptBlocks.fixture.json`` so they cannot drift.
  - ``build_qr_block`` / ``build_barcode_block`` — symbol rasterization. The register can't
    do this: bit-packing belongs on the server (same reason as the logo), and more
    importantly a country module computes the payload from a signature chain that only
    exists here.

**Both a thermal raster and a PNG data URI, always.** A receipt must print with the cable
unplugged, so a graphical block can never carry a URL — the bytes ride in the payload.

**``min_mm`` is regulated, not decorative.** Portugal mandates a QR of at least 30x30 mm at
version >= 9, ECC M (Ordinance 195/2020); Spain 30-40 mm. On 80 mm paper at 203 dpi, 30 mm is
~240 dots, so the raster is sized from the millimetres rather than guessed — an undersized
symbol is an illegal receipt, and neither the printer nor the register can measure it.
"""
import logging

from html import escape as _e

# Render order. A closed set: a block anchored to an unknown region is DROPPED rather than
# rendered somewhere arbitrary, because "somewhere arbitrary" on a fiscal receipt is worse
# than absent.
REGIONS = ("header", "pre_lines", "post_lines", "post_totals", "footer")

# Where a block may anchor on the SESSION report (X mid-shift, Z at close) — a different
# document with different landmarks: no lines, no tenders-of-a-sale, but counts and
# breakdowns. Separate from the receipt's regions on purpose: `pre_lines` on a document with
# no lines is a region that can never be right, and a country module aiming a fiscal counter
# at it would silently render nothing. The block KINDS are shared, which is the part worth
# sharing.
SESSION_REGIONS = ("header", "post_counts", "post_totals", "post_tenders", "footer")

# The closed block vocabulary. A seventh kind must land in the JS twin and the golden fixture
# too — the tests fail until all three agree.
KINDS = ("text", "kv", "divider", "qr", "barcode", "image")

# Thermal dot pitch: 203 dpi is the near-universal receipt-printer resolution.
_DOTS_PER_MM = 203 / 25.4
# 80 mm paper is ~512 printable dots, 58 mm is ~384. Never emit a symbol wider than the
# narrower roll can print, or it is silently clipped.
_MAX_THERMAL_DOTS = 384


def blocks_in(blocks, region, allowed=REGIONS):
    """The blocks anchored to one region, in declaration order, with malformed ones dropped."""
    if not isinstance(blocks, (list, tuple)):
        return []
    return [
        b
        for b in blocks
        if isinstance(b, dict)
        and b.get("kind") in KINDS
        and b.get("region") in allowed
        and b.get("region") == region
    ]


def _align_style(align):
    if align == "right":
        return "text-align:right"
    if align == "left":
        return "text-align:left"
    return "text-align:center"


def _graphic_style(block):
    """Physical sizing for a graphical block, mirroring the JS adapter. A QR is square and
    its size is regulated, so ``min_mm`` drives real millimetres rather than pixels."""
    try:
        mm = float(block.get("min_mm") or 0)
    except (TypeError, ValueError):
        mm = 0.0
    if block.get("kind") == "qr" and mm:
        return f"width:{mm:g}mm;height:{mm:g}mm"
    if mm:
        return f"width:{mm:g}mm;height:auto"
    return "max-width:100%"


def render_blocks_html(blocks, region, allowed=REGIONS):
    """One region of the block list as HTML, for the emailed receipt.

    Returns ``""`` when the region is empty — every install without a localization module,
    where the emailed receipt must look exactly as it did before this seam existed.
    """
    items = blocks_in(blocks, region, allowed)
    out = []
    i = 0
    while i < len(items):
        b = items[i]
        kind = b.get("kind")
        # Contiguous kv blocks share one table so their values line up in a single column,
        # the way Subtotal/Tax/Total already do.
        if kind == "kv":
            rows = ""
            while i < len(items) and items[i].get("kind") == "kv":
                k = items[i]
                weight = "font-weight:700;" if k.get("bold") else "color:#555;"
                rows += (
                    f"<tr><td style='{weight}'>{_e(str(k.get('label') or ''))}</td>"
                    f"<td style='text-align:right;{weight}'>{_e(str(k.get('value') or ''))}</td></tr>"
                )
                i += 1
            out.append(f"<table style='width:100%;border-collapse:collapse'>{rows}</table>")
            continue
        i += 1
        if kind == "divider":
            out.append("<hr/>")
            continue
        if kind == "text":
            style = _align_style(b.get("align"))
            if b.get("bold"):
                style += ";font-weight:700"
            else:
                style += ";color:#555"
            if b.get("size") == "md":
                style += ";font-size:14px"
            text = _e(str(b.get("text") or "")).replace("\n", "<br/>")
            out.append(f"<div style='{style}'>{text}</div>")
            continue
        if b.get("data_uri"):
            # Alt falls back to the CAPTION — real localized text the country module already
            # supplies. A bare alt="" would make a QR (whose whole content IS the image)
            # invisible to a screen reader reading the emailed receipt.
            alt = b.get("alt") or b.get("caption") or ""
            out.append(
                f"<div style='text-align:center'><img src='{_e(str(b['data_uri']))}' "
                f"alt='{_e(str(alt))}' "
                f"style='{_graphic_style(b)};display:block;margin:6px auto'/></div>"
            )
        if b.get("caption"):
            caption = _e(str(b["caption"])).replace("\n", "<br/>")
            out.append(f"<div style='text-align:center;color:#555'>{caption}</div>")
    return "".join(out)


def _thermal_dots(min_mm):
    """Dot width for a symbol that must measure at least ``min_mm`` on paper, bounded by the
    narrow roll. Rounded UP — a symbol a hair under the legal size is not compliant."""
    import math

    dots = int(math.ceil((float(min_mm) or 0) * _DOTS_PER_MM))
    return max(1, min(dots, _MAX_THERMAL_DOTS))


def build_qr_block(data, region="footer", min_mm=30, caption=None, error="m"):
    """A ``qr`` block for ``data``, rasterized for thermal AND as a PNG data URI.

    ``data`` is opaque to every renderer — Portugal passes a ``*``-delimited field string,
    Spain an HTTPS URL to the AEAT sede, Germany a DSFinV-K payload. Nothing downstream
    parses it, which is what lets one block kind serve all three.

    ``error`` is the QR error-correction level; ``"m"`` is what both the Portuguese and
    Spanish specifications require. Returns ``None`` if the symbol can't be built, so a
    caller degrades to a text block rather than raising on a receipt.
    """
    try:
        import segno
        from PIL import Image
    except ImportError:
        return None
    try:
        qr = segno.make(str(data), error=error)
        target = _thermal_dots(min_mm)
        # Snap to a whole number of dots per module: a module rendered a fractional dot wide
        # dithers into a symbol that looks fine on screen and does not scan off paper.
        border = 2
        modules = qr.symbol_size(scale=1, border=border)[0]
        if modules > _MAX_THERMAL_DOTS:
            # One dot per module already overflows the narrow roll — the payload is too large
            # to print legibly at all. Clipping it would produce a symbol that never scans and
            # prints without complaint, so refuse and let the caller fall back to text.
            return None
        scale = max(1, -(-target // modules))  # ceil division
        # The snap can overshoot the roll (modules * scale > the cap), so step back down.
        # The cap wins over `min_mm`: a symbol wider than the paper is clipped, and a clipped
        # QR is worth less than a slightly small one.
        while modules * scale > _MAX_THERMAL_DOTS and scale > 1:
            scale -= 1
        import io

        buf = io.BytesIO()
        qr.save(buf, kind="png", scale=scale, border=border)
        buf.seek(0)
        img = Image.open(buf)
        img.load()
    except Exception:
        # Degrade to no block rather than raise — a receipt must still print. But say why:
        # a silent None here is a receipt missing a QR the law requires, and the cause
        # (a payload the encoder rejects vs. a broken install) is invisible from the slip.
        # This is louder than the barcode case on purpose — a missing barcode is a
        # convenience lost, a missing fiscal QR is an invalid receipt.
        logging.getLogger(__name__).error(
            "Receipt QR could not be rendered for %r — the receipt will print WITHOUT it",
            data,
            exc_info=True,
        )
        return None
    from ._receipt_logo import pack_mono_raster, png_data_uri

    mono = img.convert("L").point(lambda v: 0 if v < 128 else 255, mode="1")
    return {
        "region": region,
        "kind": "qr",
        "data": str(data),
        "raster": pack_mono_raster(mono),
        "data_uri": png_data_uri(mono.convert("L")),
        "min_mm": min_mm,
        **({"caption": caption} if caption else {}),
    }


# python-barcode's provider names for the symbologies a block may declare. Kept explicit
# rather than lowercasing the block's value: the block vocabulary is closed, and an unknown
# symbology must fail to a text fallback rather than reach the encoder as a guess.
_SYMBOLOGIES = {"Code128": "code128", "EAN13": "ean13"}


def build_barcode_block(data, symbology="Code128", region="post_totals", min_mm=25, caption=None,
                        height_mm=12.0):
    """A ``barcode`` block, same dual-form contract as ``build_qr_block``.

    Rendered at the thermal dot pitch so the bars land on whole dots — a linear symbol
    resampled onto a fractional pitch loses the narrow bars and stops scanning, which a
    visual check on screen will not reveal.

    Returns ``None`` when the payload can't be encoded (an EAN13 needs 12-13 digits, for
    instance), so a caller degrades to a text block rather than raising on a receipt.
    """
    provider = _SYMBOLOGIES.get(symbology)
    if not provider:
        return None
    try:
        import io

        import barcode
        from barcode.writer import ImageWriter
        from PIL import Image

        buf = io.BytesIO()
        barcode.get(str(provider), str(data), writer=ImageWriter()).write(
            buf,
            options={
                "module_height": float(height_mm),
                "write_text": False,   # the caption carries the human-readable form
                "quiet_zone": 2.0,
                "dpi": round(_DOTS_PER_MM * 25.4),  # 203 — the thermal pitch
            },
        )
        buf.seek(0)
        img = Image.open(buf)
        img.load()
    except Exception:
        # Degrade to no block rather than raise — a receipt must still print. But say why
        # in the log: a silent None is indistinguishable from "this payload is not
        # encodable", and the two need different fixes (a missing font on the host vs a
        # 5-digit EAN13).
        logging.getLogger(__name__).warning(
            "Barcode %s could not be rendered for %r", symbology, data, exc_info=True
        )
        return None
    # Never exceed the narrow roll: a clipped linear symbol is unscannable and prints without
    # complaint. Downscale proportionally rather than cropping.
    if img.width > _MAX_THERMAL_DOTS:
        height = max(1, round(img.height * _MAX_THERMAL_DOTS / img.width))
        img = img.resize((_MAX_THERMAL_DOTS, height))
    from ._receipt_logo import pack_mono_raster, png_data_uri

    mono = img.convert("L").point(lambda v: 0 if v < 128 else 255, mode="1")
    return {
        "region": region,
        "kind": "barcode",
        "symbology": symbology,
        "data": str(data),
        "raster": pack_mono_raster(mono),
        "data_uri": png_data_uri(mono.convert("L")),
        "min_mm": min_mm,
        **({"caption": caption} if caption else {}),
    }
