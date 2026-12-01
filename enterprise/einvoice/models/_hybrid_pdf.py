# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Factur-X / ZUGFeRD hybrid PDF: the invoice's own printed PDF, rendered as PDF/A-3B with
the CII carried inside it as `factur-x.xml`.

Factur-X 1.0 (France) and ZUGFeRD 2.x (Germany) are one specification: the file name, the
XMP properties and their extension schema below are shared, and the EN 16931 profile is
told apart from the others only by `fx:ConformanceLevel`. The PDF/A-3 part (fonts, output
intent, associated file, XMP) is the report engine's (`PdfAttachment`).

Prefixed helper module — not a model file.
"""

from fullfinity.engine.base import get_model, t, UserError
from fullfinity.engine.reports import PdfAttachment, generate_pdf_bytes

FILENAME = "factur-x.xml"
_FX_NS = "urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#"

# The fx: properties, declared as a PDF/A extension schema (PDF/A forbids an XMP property
# whose schema the file does not declare) — the declaration the Factur-X specification fixes.
_FX_PROPERTIES = (
    ("DocumentFileName", "The name of the embedded XML document"),
    ("DocumentType", "The type of the hybrid document in capital letters, e.g. INVOICE or ORDER"),
    ("Version", "The actual version of the standard applying to the embedded XML document"),
    ("ConformanceLevel", "The conformance level of the embedded XML document"),
)


def facturx_xmp(conformance_level: str) -> str:
    props = "".join(
        f"<rdf:li rdf:parseType=\"Resource\"><pdfaProperty:name>{name}</pdfaProperty:name>"
        f"<pdfaProperty:valueType>Text</pdfaProperty:valueType>"
        f"<pdfaProperty:category>external</pdfaProperty:category>"
        f"<pdfaProperty:description>{desc}</pdfaProperty:description></rdf:li>"
        for name, desc in _FX_PROPERTIES
    )
    return (
        "<rdf:Description rdf:about=\"\" "
        "xmlns:pdfaExtension=\"http://www.aiim.org/pdfa/ns/extension/\" "
        "xmlns:pdfaSchema=\"http://www.aiim.org/pdfa/ns/schema#\" "
        "xmlns:pdfaProperty=\"http://www.aiim.org/pdfa/ns/property#\">"
        "<pdfaExtension:schemas><rdf:Bag><rdf:li rdf:parseType=\"Resource\">"
        "<pdfaSchema:schema>Factur-X PDFA Extension Schema</pdfaSchema:schema>"
        f"<pdfaSchema:namespaceURI>{_FX_NS}</pdfaSchema:namespaceURI>"
        "<pdfaSchema:prefix>fx</pdfaSchema:prefix>"
        f"<pdfaSchema:property><rdf:Seq>{props}</rdf:Seq></pdfaSchema:property>"
        "</rdf:li></rdf:Bag></pdfaExtension:schemas></rdf:Description>"
        f"<rdf:Description rdf:about=\"\" xmlns:fx=\"{_FX_NS}\">"
        "<fx:DocumentType>INVOICE</fx:DocumentType>"
        f"<fx:DocumentFileName>{FILENAME}</fx:DocumentFileName>"
        "<fx:Version>1.0</fx:Version>"
        f"<fx:ConformanceLevel>{conformance_level}</fx:ConformanceLevel>"
        "</rdf:Description>"
    )


async def render_hybrid_pdf(document, cii_xml: bytes, conformance_level: str = "EN 16931") -> bytes:
    """The document's printed invoice as a PDF/A-3B carrying `cii_xml` as factur-x.xml.

    The relationship is `Alternative`: the XML states the same invoice as the PDF, in the
    form a machine reads (Factur-X 1.0.07 / ZUGFeRD 2.3 for the EN 16931 profile)."""
    report = await get_model("ReportAction").filter(identifier="financial_document_print").first()
    if not report:
        raise UserError(t("The invoice print report is not available."))
    content, _filename, _media = await generate_pdf_bytes(
        report.id, "FinancialDocument", [document.id], company_id=document.company_id,
        attachment=PdfAttachment(
            filename=FILENAME,
            content=cii_xml,
            mime_type="text/xml",
            relationship="Alternative",
            description="Factur-X / ZUGFeRD invoice data (EN 16931 CII)",
            xmp=facturx_xmp(conformance_level),
        ),
    )
    return content
