# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Server-side document conversion for inline preview.

Office formats (Word/Excel/PowerPoint/OpenDocument) have no native browser
preview, so we render them to PDF with **LibreOffice headless** — entirely on our
own server, never handing the document to an external viewer (which would break
self-hosted/air-gapped installs and leak customers' documents to a third party).
The resulting PDF is previewed by the same viewer used for real PDFs.

Env-free (bytes in, bytes out) so it's unit-testable and callable from anywhere.
"""
import os
import shutil
import subprocess
import tempfile

# Extensions we can render to PDF via LibreOffice. PDFs/images preview directly
# and are intentionally NOT here.
OFFICE_EXTS = {
    ".doc", ".docx", ".odt", ".rtf",
    ".xls", ".xlsx", ".ods", ".csv",
    ".ppt", ".pptx", ".odp",
}


def _soffice():
    return shutil.which("soffice") or shutil.which("libreoffice")


def is_office(filename: str) -> bool:
    """True when `filename` is an Office document we can render to PDF."""
    return os.path.splitext(filename or "")[1].lower() in OFFICE_EXTS


def office_to_pdf(file_bytes: bytes, filename: str):
    """Convert an Office document to PDF via LibreOffice headless.

    Returns the PDF bytes, or None if conversion isn't possible (LibreOffice not
    installed, unsupported input, or a conversion failure) — callers fall back to
    a plain download in that case. A private per-call UserInstallation profile
    keeps concurrent conversions from fighting over the shared LibreOffice lock.
    """
    soffice = _soffice()
    if not soffice or not file_bytes:
        return None

    tmp = tempfile.mkdtemp(prefix="doc_preview_")
    try:
        ext = os.path.splitext(filename or "file")[1] or ".bin"
        src = os.path.join(tmp, "input" + ext)
        with open(src, "wb") as fh:
            fh.write(file_bytes)

        profile = os.path.join(tmp, "profile")
        subprocess.run(
            [
                soffice, "--headless", "--norestore",
                f"-env:UserInstallation=file://{profile}",
                "--convert-to", "pdf", "--outdir", tmp, src,
            ],
            capture_output=True,
            timeout=120,
        )
        out = os.path.join(tmp, "input.pdf")
        if os.path.exists(out):
            with open(out, "rb") as fh:
                return fh.read()
        return None
    except Exception:
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


#: Indexed text is for finding a document, not storing it: the first part is plenty.
MAX_INDEXED_CHARS = 200_000


def extract_text(content, mimetype):
    """Searchable text from a file's bytes: a PDF's text layer, or a text file decoded.
    Returns "" for anything else, or for a file that cannot be read."""
    mimetype = mimetype or ""
    try:
        if mimetype == "application/pdf" or content[:5] == b"%PDF-":
            import fitz

            with fitz.open(stream=content, filetype="pdf") as doc:
                parts, size = [], 0
                for page in doc:
                    text = page.get_text()
                    parts.append(text)
                    size += len(text)
                    if size >= MAX_INDEXED_CHARS:
                        break
            return " ".join(" ".join(parts).split())[:MAX_INDEXED_CHARS]
        if mimetype.startswith("text/"):
            return content.decode("utf-8", errors="replace")[:MAX_INDEXED_CHARS]
    except Exception:
        return ""
    return ""
