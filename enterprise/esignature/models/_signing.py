# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""PAdES cryptographic sealing — turns a completed document into a self-verifying,
tamper-evident PDF.

After the fields are stamped and the certificate appended, the finished PDF is
digitally signed with the platform's signing certificate (a PAdES signature via
pyHanko). Any later modification invalidates the signature, so integrity no longer
depends on comparing a hash against our database — the document proves itself, and
any PDF reader (Adobe, etc.) shows the signature and flags tampering.

The signing identity is a **platform/deployment seal** (like the "DocuSign, Inc."
signature on a completed envelope), NOT a per-signer PKI identity — individual
signer identity is captured in the audit trail + visible signatures. The seal
attests that the document was completed through this platform and is unaltered.

Key material, in order of precedence:
  1. A real cert configured in config (`ESIGNATURE_SIGNING_CERT` / `_KEY` [/ `_KEY_PASSWORD`])
     — use a CA-issued cert in production for a trusted chain.
  2. Otherwise a per-database self-signed cert, generated once and persisted under
     the filestore. Self-signed still gives full integrity/tamper-evidence (trust
     of the *chain* is a separate axis a deployer can upgrade later).
"""
import io
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

from fullfinity.engine.config import get_config
from fullfinity.engine.logging import setup_logger

logger = setup_logger()

_SIGNER_CACHE = {}  # db_name -> SimpleSigner (avoid re-reading/parsing per completion)


def _signing_dir(db_name, store_id=None):
    """Where this database's signing key and certificate live.

    Keyed by the database's filestore id, like everything else it stores — so the keys travel
    with a rename or a restore under another name, are enumerated by backup, and are removed
    when the database is dropped. Keyed by the NAME they were none of those things: the drop
    removes `<store_id>`, so a name-keyed directory was left behind for every database ever
    created, and a backup silently omitted the one file that makes past signatures verifiable.

    An install that already has keys under the old name KEEPS them. Moving them would be a
    one-way change to the identity every document signed so far was sealed with, for no gain
    the operator asked for — so the legacy path wins wherever it exists, and only databases
    that have never signed anything take the new one.
    """
    root = Path(get_config("FILESTORE_PATH"))
    legacy = root / db_name / "esignature"
    if legacy.is_dir():
        return legacy
    return root / (store_id or db_name) / "esignature"


def _generate_self_signed(common_name, org_name):
    """Return (cert_pem_bytes, key_pem_bytes) for a fresh 2048-bit RSA signing cert."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, common_name),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, org_name),
    ])
    # Fixed-ish validity window; Date.now() is available in normal app code (only
    # workflow scripts forbid it), so real time is fine here.
    now = datetime.now(timezone.utc) - timedelta(days=1)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now).not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=True, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=False,
            crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return cert_pem, key_pem


def get_signer(db_name, org_name="Fullfinity", store_id=None):
    """Return a cached pyHanko SimpleSigner for this database (config cert or the
    persisted per-DB self-signed seal, generated on first use)."""
    if db_name in _SIGNER_CACHE:
        return _SIGNER_CACHE[db_name]

    from pyhanko.sign.signers import SimpleSigner

    cert_path = get_config("ESIGNATURE_SIGNING_CERT", None)
    key_path = get_config("ESIGNATURE_SIGNING_KEY", None)
    if cert_path and key_path:
        passphrase = get_config("ESIGNATURE_SIGNING_KEY_PASSWORD", None)
        signer = SimpleSigner.load(
            key_path, cert_path,
            key_passphrase=passphrase.encode() if passphrase else None)
    else:
        d = _signing_dir(db_name, store_id)
        d.mkdir(parents=True, exist_ok=True)
        cert_file = d / "signing_cert.pem"
        key_file = d / "signing_key.pem"
        if not (cert_file.exists() and key_file.exists()):
            cert_pem, key_pem = _generate_self_signed("Fullfinity Sign", org_name or "Fullfinity")
            key_file.write_bytes(key_pem)
            os.chmod(key_file, 0o600)
            cert_file.write_bytes(cert_pem)
        signer = SimpleSigner.load(str(key_file), str(cert_file))

    if signer is None:
        raise RuntimeError("Could not load an e-signature signing certificate")
    _SIGNER_CACHE[db_name] = signer
    return signer


async def seal_pdf(pdf_bytes, signer, reason):
    """Apply a PAdES signature over the whole PDF; return the sealed bytes.

    Uses pyHanko's async entrypoint — the synchronous `sign_pdf` wraps
    `asyncio.run()` internally and blows up when called from within the server's
    already-running event loop."""
    from pyhanko.sign import signers, PdfSignatureMetadata
    from pyhanko.sign.fields import SigSeedSubFilter
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter

    writer = IncrementalPdfFileWriter(io.BytesIO(pdf_bytes))
    meta = PdfSignatureMetadata(
        field_name="FullfinitySeal",
        reason=reason,
        subfilter=SigSeedSubFilter.PADES,
    )
    out = await signers.async_sign_pdf(writer, meta, signer=signer)
    return out.getvalue()
