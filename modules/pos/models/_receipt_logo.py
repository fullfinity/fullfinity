# SPDX-License-Identifier: Apache-2.0
"""Server-side receipt-logo rasterization (Pillow).

Turns a company logo image into receipt-ready forms, computed once on the server and cached
into the register bootstrap so they all work offline:

  - ``data_uri``: a bounded **color** PNG data URI for the HTML/graphical receipts (browser till
    slip, which must render offline; also fine for the emailed/PDF receipts).
  - ``mono_preview``: a PNG of the *actual* 1-bit dithered thermal bitmap, so the on-screen
    preview can show how the logo really looks on a thermal slip (coarser than the clean color
    image) instead of misleading the cashier.
  - ``raster``: the 1-bit monochrome raster for thermal ESC/POS printers, packed MSB-first with
    1 = black dot, rows byte-aligned — the layout the Epson ePOS-Print and Star WebPRNT
    ``<image>`` elements expect. Doing the resize + dither here (deterministic, testable) rather
    than on the register keeps the fiddly bit-packing out of the sealed client bundle.

Returns ``None`` when there's no logo or the image can't be decoded (e.g. an SVG logo — Pillow
can't rasterize vector art), so callers degrade cleanly to a text/no-logo header.
"""
import base64
import io

# 80mm thermal paper at 203 dpi is ~512 printable dots; 58mm is ~384. 384 prints centered on
# both, so it's the safe universal width for a logo that must not overflow the narrower roll.
_THERMAL_WIDTH = 384
# Bound the HTML logo so the data URI (which rides in the bootstrap payload) stays small.
_HTML_MAX_WIDTH = 220


def pack_mono_raster(mono):
    """Pack a Pillow mode-"1" image into the raster the ESC/POS ``<image>`` elements expect:
    MSB-first, 1 = black dot, each row padded to a byte boundary.

    Shared with ``_receipt_blocks`` (fiscal QR/barcode symbols) so there is exactly ONE
    bit-packing implementation — a symbol packed even slightly differently prints as noise,
    and nothing about the printed result would say why.
    """
    width, height = mono.size
    row_bytes = (width + 7) // 8
    raster = bytearray(row_bytes * height)
    px = mono.load()
    for y in range(height):
        base = y * row_bytes
        for x in range(width):
            if px[x, y] == 0:  # black dot
                raster[base + (x >> 3)] |= 0x80 >> (x & 7)
    return {"width": width, "height": height, "data": base64.b64encode(bytes(raster)).decode()}


def png_data_uri(img):
    """A ``data:image/png;base64,…`` URI for ``img`` — the offline-safe form for every
    HTML/on-screen receipt surface (a URL would not load with the cable unplugged)."""
    return _png_data_uri(img)


def _png_data_uri(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def build_receipt_logo(source):
    """Rasterize the logo from ``source`` — a path or a file-like object. Returns a dict or ``None``.

    Takes a file-like object as well as a path because the logo may live in object storage,
    where there is no local file to name; the bytes are handed over directly rather than
    staged on disk for the sake of a signature.

    {"data_uri": "<color PNG>",           # graphical receipts (browser/email/PDF)
     "mono_preview": "<dithered PNG>",    # faithful on-screen preview of the thermal look
     "raster": {"width": int, "height": int, "data": "<base64 1-bit raster>"}}
    """
    from PIL import Image

    try:
        src = Image.open(source)
        src.load()
    except Exception:
        return None

    # Flatten any transparency onto white (receipt paper is white).
    src = src.convert("RGBA")
    composited = Image.alpha_composite(Image.new("RGBA", src.size, (255, 255, 255, 255)), src)
    if composited.width < 1 or composited.height < 1:
        return None

    # Graphical form: bounded-width COLOR PNG data URI.
    color = composited.convert("RGB")
    if color.width > _HTML_MAX_WIDTH:
        color = color.resize((_HTML_MAX_WIDTH, max(1, round(color.height * _HTML_MAX_WIDTH / color.width))))
    data_uri = _png_data_uri(color)

    # Thermal form: grayscale → resize to the printer dot width → dither to 1-bit (mode "1":
    # 0=black, 255=white). The SAME mono image feeds both the printer raster and the preview
    # PNG, so the preview shows exactly what will print.
    tw = _THERMAL_WIDTH
    th = max(1, round(composited.height * tw / composited.width))
    mono = composited.convert("L").resize((tw, th)).convert("1")  # default Floyd–Steinberg dither

    # Preview PNG of the dithered bitmap (what the thermal slip actually looks like).
    mono_preview = _png_data_uri(mono.convert("L"))

    return {
        "data_uri": data_uri,
        "mono_preview": mono_preview,
        "raster": pack_mono_raster(mono),
    }
