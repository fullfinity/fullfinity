# SPDX-License-Identifier: Apache-2.0
import hashlib
import secrets
from datetime import datetime

from fullfinity.engine.base import *


def _hash_secret(secret):
    """One-way hash of a device secret. Only the hash is stored — the raw secret lives solely
    in the device's httpOnly cookie, so the DB never holds a usable credential."""
    return hashlib.sha256((secret or "").encode()).hexdigest()


class AttendanceTerminalDevice(Model):
    """A paired attendance-terminal device — the real credential behind the terminal page.

    The terminal URL's token can only PAIR a device (and only while the company's pairing window
    is open); once paired, the device holds an httpOnly cookie whose secret hashes to
    `secret_hash` here, and THAT authorizes every subsequent call (config / employees / identify /
    punch). So a leaked link is inert after pairing closes — ongoing access is the device cookie,
    not the URL. Each pairing is a row here: named, IP-stamped, last-seen, and revocable (archive
    it to kill the device instantly)."""

    _verbose_name = "Attendance Terminal Device"
    _name_field = "label"

    company = ManyToOne(
        "Company",
        related_name="attendance_terminal_devices",
        required=True,
        on_delete="CASCADE",
        description="Company",
    )
    label = Char(
        max_length=255,
        description="Device",
        hint="A name for this terminal device (e.g. 'Front Door Tablet'). Set it after pairing.",
    )
    # The hash of the cookie secret. write_only so it never serializes to any client.
    secret_hash = Char(max_length=128, required=True, clone=False, write_only=True, description="Secret Hash")
    paired_at = Datetime(description="Paired On")
    last_seen = Datetime(description="Last Seen")
    ip_last = Char(max_length=64, description="Last IP", hint="IP address of the most recent punch from this device.")
    active = Boolean(default=True, description="Active")

    async def pair(cls, company_id, ip=None, label=None):
        """Mint a new device for a company and return (device, raw_secret). The raw secret is set
        as the device's httpOnly cookie by the caller; only its hash is persisted here."""
        raw = secrets.token_urlsafe(32)
        now = utc_now()
        device = await cls.create(
            company=company_id,
            label=label or "Terminal device",
            secret_hash=_hash_secret(raw),
            paired_at=now,
            last_seen=now,
            ip_last=ip or "",
            active=True,
        )
        return device, raw

    async def resolve(cls, secret):
        """The active device whose cookie secret matches, or None (unknown/revoked)."""
        if not secret:
            return None
        return await cls.filter(secret_hash=_hash_secret(secret), active=True).first()

    async def touch(self, ip=None):
        """Record a live call from this device: bump last_seen and the known IP, so the Paired
        Devices list shows when and from where each tablet last punched."""
        vals = {"last_seen": utc_now()}
        if ip:
            vals["ip_last"] = ip
        await self.update(**vals)
