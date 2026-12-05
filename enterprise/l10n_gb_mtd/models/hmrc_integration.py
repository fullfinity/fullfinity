# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""HMRC Making Tax Digital on the shared Integration record.

Each company signs in to HMRC with its own Government Gateway account; the grant (an access
token for four hours, a single-use refresh token, eighteen months in all) is stored per company.
The sign-in and every refresh go through the broker on fullfinity.com (`_broker`), which holds
our HMRC client secret; the API calls go straight to HMRC with the company's token and the
fraud-prevention headers HMRC requires by law (`_fraud`).

Test mode is HMRC's sandbox; Live is production. The Sandbox URL override points the API at a
stub (the broker is addressed by HMRC_BROKER_URL in config).
"""

import asyncio
import contextlib
import ipaddress
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

from fullfinity.engine.base import *
from fullfinity.engine.vendor_service import licence_reference

from . import _broker, _fraud
from ._hmrc_api import HMRC_API_PRODUCTION, HMRC_API_SANDBOX, HmrcClient, HmrcError

MODULE = "l10n_gb_mtd"
PRODUCT_NAME = "Fullfinity"
# HMRC access tokens last four hours. The scheduled renewal (every 30 minutes) renews any with
# less than three left, so a company always holds two and a half hours or more of working
# access — the time filing keeps working if fullfinity.com, which every renewal goes through,
# is unreachable.
RENEW_AHEAD = 3 * 3600


def vrn_of(tax_number):
    """The nine-digit VAT registration number in a company's Tax ID ("GB 123 4567 89")."""
    digits = "".join(c for c in (tax_number or "") if c.isdigit())
    return digits if len(digits) == 9 else None


class HmrcMtdIntegration(Model):
    _verbose_name = "HMRC Making Tax Digital"
    __inherit__ = "Integration"

    hmrc_access_token = Encrypted(description="HMRC Access Token", company_scoped=True)
    hmrc_refresh_token = Encrypted(description="HMRC Refresh Token", company_scoped=True)
    hmrc_token_expires = Integer(
        description="HMRC Token Expiry", company_scoped=True,
        hint="When the access token stops working, in seconds since 1970.",
    )
    hmrc_connected_on = Date(description="Connected to HMRC On", company_scoped=True)
    hmrc_connected = Boolean(
        description="Connected to HMRC", calculate="calc_hmrc_connected", store=False,
    )
    # The single-use value a sign-in carries to HMRC and back, proving the return belongs to
    # the attempt this company started.
    hmrc_connect_nonce = Char(max_length=64, company_scoped=True)

    @Model.calculate("hmrc_refresh_token")
    async def calc_hmrc_connected(self):
        for record in self:
            record.hmrc_connected = bool(record.hmrc_refresh_token)

    @Model.calculate()
    async def calc_supports_test_mode(self):
        await super().calc_supports_test_mode()
        for record in self:
            if record.identifier == MODULE:
                record.supports_test_mode = True

    @Model.calculate()
    async def calc_supports_enable(self):
        await super().calc_supports_enable()
        for record in self:
            if record.identifier == MODULE:
                record.supports_enable = False      # configured by signing in, not a switch

    async def hmrc(cls):
        """The HMRC integration record.

        Read elevated: it holds the company's HMRC connection, which the VAT filer uses on the
        company's behalf without being an administrator — the Integration model itself is
        admin-only, and reading it as the filer refused every check, submission and renewal."""
        with elevate():
            record = await cls.filter(identifier=MODULE).first()
        if record is None:
            raise ConfigurationError("The HMRC integration record is missing; update the l10n_gb_mtd module.")  # i18n: diagnostic
        return record

    def _environment(self):
        return "production" if self.integration_mode == "Live" else "sandbox"

    # --- signing in ---------------------------------------------------------------------

    @Model.client_callable
    async def action_connect_hmrc(self):
        """Send the user to HMRC to grant this company's VAT access (opens in a new tab)."""
        company = await get_model("Company").filter(id=env_ctx.get().company_id).first()
        if not vrn_of(company.tax_number):
            raise UserError(t(
                "Enter {company}'s VAT registration number as its Tax ID before connecting to HMRC.",
                company=company.display_name,
            ))
        nonce = secrets.token_urlsafe(32)
        self.hmrc_connect_nonce = nonce
        await self.save()
        base = (await get_app_config("base_url", company.id)) or ""
        return_url = f"{base.rstrip('/')}/api/l10n_gb_mtd/connected/{company.id}"
        try:
            url = await _broker.start(self._environment(), return_url, nonce)
        except _broker.BrokerError as exc:
            raise _broker_refusal(exc, t("HMRC sign-in could not be started: {reason}", reason=str(exc))) from exc
        return {"type": "url", "url": url, "target": "_blank"}

    async def finish_hmrc_connect(self, state, handoff):
        """The browser is back from HMRC with the broker's handoff. Accepted only when it
        echoes this company's nonce, which is burnt first so the return cannot be replayed."""
        import hmac

        nonce = self.hmrc_connect_nonce
        if not nonce or not state or not hmac.compare_digest(nonce.encode(), state.encode()):
            raise UserError(t("This HMRC sign-in link is no longer valid. Start the connection again."))
        self.hmrc_connect_nonce = None
        await self.save()
        if not handoff:
            raise UserError(t("HMRC did not grant access. Start the connection again to retry."))
        try:
            tokens = await _broker.redeem(handoff)
        except _broker.BrokerError as exc:
            raise _broker_refusal(exc, t("HMRC access could not be collected: {reason}", reason=str(exc))) from exc
        self._store_tokens(tokens)
        self.hmrc_connected_on = datetime.now(timezone.utc).date()
        await self.save()

    @Model.client_callable
    async def action_disconnect_hmrc(self):
        self.hmrc_access_token = None
        self.hmrc_refresh_token = None
        self.hmrc_token_expires = 0
        self.hmrc_connected_on = None
        await self.save()
        return {"type": "notify", "color": "green", "message": t("Disconnected from HMRC.")}

    def _store_tokens(self, tokens):
        self.hmrc_access_token = tokens["access_token"]
        self.hmrc_refresh_token = tokens["refresh_token"]
        self.hmrc_token_expires = int(time.time()) + int(tokens.get("expires_in") or 0)

    async def _hmrc_access_token(self):
        """A working access token: the stored one while it has a minute left, else a renewal."""
        token = await self._renew_hmrc_access(ahead=60)
        if token is None:
            raise UserError(t("HMRC access for this company has ended. Connect to HMRC again."))
        return token

    async def _renew_hmrc_access(self, ahead):
        """The access token, renewed first when it has less than `ahead` seconds left. None when
        the company is not connected, or HMRC says the grant has ended (eighteen months, or
        revoked) — the stored tokens are then cleared, so the company shows as disconnected.

        HMRC refresh tokens are single-use and a renewal voids the previous access token, so
        renewals are serialised per company and the second reuses the first's."""
        if self.hmrc_access_token and self.hmrc_token_expires > time.time() + ahead:
            return self.hmrc_access_token
        if not self.hmrc_refresh_token:
            return None
        # A live renewal voids the grant the token came from, so a COPY renewing would cut
        # production off from HMRC. The broker is not reached through `api_base_url`, so
        # liveness is asked here; a sandbox grant is the copy's to spend.
        if self.integration_mode == "Live":
            await self.refuse_unless_live()
        env = env_ctx.get()
        # Renewal rewrites the stored connection on the company's behalf — elevated for the
        # same reason `hmrc()` reads it elevated.
        async with env.valstore(MODULE).lock(f"refresh:{env.company_id}", timeout=30.0), _elevated():
            fresh = await type(self).filter(id=self.id).first()
            if fresh.hmrc_access_token and fresh.hmrc_token_expires > time.time() + ahead:
                return fresh.hmrc_access_token
            if not fresh.hmrc_refresh_token:
                return None
            try:
                tokens = await _broker.refresh(self._environment(), fresh.hmrc_refresh_token)
            except _broker.BrokerError as exc:
                if exc.error == "invalid_grant":
                    await fresh.update(hmrc_access_token=None, hmrc_refresh_token=None, hmrc_token_expires=0)
                    return None
                raise _broker_refusal(exc, t("HMRC access could not be renewed: {reason}", reason=str(exc))) from exc
            fresh._store_tokens(tokens)
            await fresh.save()
            return fresh.hmrc_access_token

    async def cron_renew_hmrc_access(cls):
        """Renew every connected company's access before it runs low (RENEW_AHEAD). One job per
        company (`renew_hmrc_access_job`): renewing rotates the company's refresh token at HMRC,
        and done for every company in one transaction, one company's error rolled back the new
        tokens the others had already been given — leaving them holding spent ones."""
        companies = await get_model("Company").filter(active=True).all()
        for company in companies:
            await enqueue(cls.renew_hmrc_access_job, company.id, key=f"hmrc_access:{company.id}", attempts=1)
        return len(companies)

    async def renew_hmrc_access_job(cls, company_id):
        """Renew one company's HMRC access — a background job. A company whose renewal fails
        keeps what it holds and is tried again on the next run; one whose grant has ended is
        disconnected, which its Tax Return then says."""
        with as_company(company_id):
            integration = await cls.hmrc()
            if not integration.hmrc_refresh_token:
                return
            try:
                if await integration._renew_hmrc_access(ahead=RENEW_AHEAD) is None:
                    logger.warning("%s: HMRC access for company %s has ended; it must connect again.",
                                   env_ctx.get().db_name, company_id)
            except UserError as exc:
                logger.warning("%s: HMRC access for company %s was not renewed: %s",
                               env_ctx.get().db_name, company_id, exc)

    # --- calling HMRC -------------------------------------------------------------------

    async def _fraud_headers(self):
        env = env_ctx.get()
        from fullfinity.engine.middleware import get_request_ctx

        user = env.user
        client_ip = get_request_ctx("client_ip")
        base = (await get_app_config("base_url", env.company_id)) or ""
        vendor_ip = await _public_ip_of(urlparse(base).hostname)
        licence = await licence_reference()
        import fullfinity

        return _fraud.build(
            browser=get_request_ctx("client_report"),
            client_ip=client_ip,
            client_ip_at=get_request_ctx("client_seen_at"),
            client_port=get_request_ctx("client_port"),
            user_ids={"fullfinity": f"{env.db_name}:{user.id}"} if user else {},
            multi_factor=get_request_ctx("client_multi_factor") or [],
            vendor_ip=vendor_ip,
            forwarded=[(vendor_ip, client_ip)] if vendor_ip and client_ip else [],
            product_name=PRODUCT_NAME,
            versions={"fullfinity": fullfinity.__version__},
            licence_ids={"fullfinity": licence} if licence else {},
        )

    async def client(self):
        api = await self.api_base_url(HMRC_API_SANDBOX, HMRC_API_PRODUCTION)
        return HmrcClient(api, await self._hmrc_access_token(), await self._fraud_headers())


@contextlib.asynccontextmanager
async def _elevated():
    with elevate():
        yield


def _broker_refusal(exc, message):
    """What to tell the user when the broker refuses: an unlicensed install is told that, plainly."""
    if exc.error == "unlicensed":
        return UserError(t("Filing VAT returns with HMRC needs an active Fullfinity licence."))
    return UserError(message)


async def _public_ip_of(host):
    """The public address our host name resolves to — the one the user's browser reached."""
    if not host:
        return None
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443)
    except OSError:
        return None
    for *_rest, address in infos:
        ip = ipaddress.ip_address(address[0])
        if ip.is_global:
            return str(ip)
    return None
