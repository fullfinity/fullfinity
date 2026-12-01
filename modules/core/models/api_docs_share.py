# SPDX-License-Identifier: Apache-2.0
import secrets

from fullfinity.engine.base import *


class ApiDocsShare(Model):
    """DB-wide singleton holding the shareable-API-docs enable flag and its secret share token.

    The generated, per-DB API reference is served at ``/api-docs``. It's private by default; an
    admin enables it here and hands the share link (which embeds ``token``) to their integrators.
    Rotating the token revokes every previously-shared link at once. There is exactly one row per
    database (``get_singleton``)."""

    _verbose_name = "API Documentation"
    _api_doc = False  # never document the share-management model in its own generated reference

    name = Char(max_length=64, default="API Documentation", readonly=True, description="Name")
    enabled = Boolean(
        default=False,
        description="Publish shareable docs",
        hint="When on, the share link below opens a read-only API reference for this workspace.",
    )
    token = Char(
        max_length=96,
        readonly=True,
        description="Share token",
        hint="Secret embedded in the share link. Rotate it to instantly revoke every existing link.",
    )
    share_url = Char(url=True,
        calculate="_calc_share_url",
        store=False,
        readonly=True,
        description="Share link",
        hint="Send this link to your integrators. Rotate the token to revoke it.",
    )

    @Model.calculate("token")
    async def _calc_share_url(self):
        # The install's public URL is maintained per-DB from the request origin, so the link is a
        # full, clickable URL rather than a bare path.
        base = await get_base_url()
        for rec in self:
            rec.share_url = f"{base}/api-docs?token={rec.token}" if rec.token else ""

    async def get_singleton(cls):
        """Return the one share record, creating it (with a fresh token) on first access."""
        rec = await cls.filter().order_by("id ASC").first()
        if not rec:
            rec = (await cls.create(name="API Documentation", token=secrets.token_urlsafe(36), enabled=False))[0]
        elif not rec.token:
            await rec.update(token=secrets.token_urlsafe(36))
            await rec.fetch_related()
        return rec

    async def materialize(cls):
        """``on_open`` hook for the settings action — ensure the singleton exists before render."""
        await cls.get_singleton()

    async def rotate_token(self):
        """Mint a fresh token, revoking every link that carried the old one."""
        for rec in self:
            await rec.update(token=secrets.token_urlsafe(36))
        return True
