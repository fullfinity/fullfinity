# SPDX-License-Identifier: Apache-2.0
"""Built-in sending for Cloud workspaces — email that works before anyone connects a mailbox.

A Cloud workspace (SaaS mode) with no outgoing server of its own sends through the platform's
Amazon SES account, as ``mail@<workspace host>`` under the company's name — and mail to any
address at that host comes back in through the Cloud's inbound service (``receive``). The SES keys are in
the node's server config (``SES_ACCESS_KEY_ID`` / ``SES_SECRET_ACCESS_KEY`` / ``SES_REGION``),
scoped by IAM to sending from the Cloud domain — a Cloud tenant runs no code of its own, so it
cannot read them. Self-hosted and Deploy installs never take this path.

How much a workspace may send is ONE number the control plane pushes into its database with the
seat cap (``saas_mail_daily_cap``): a trial's small allowance, a paid plan's larger one, 0 for a
workspace suspended for bounces or complaints. The day's count is kept in the shared store, so
every worker of the node meters the same allowance.
"""
import asyncio
from datetime import datetime, timezone
from urllib.parse import urlparse

from fullfinity.engine.base import UserError, get_app_config, t, t_plural
from fullfinity.engine.config import get_config
from fullfinity.engine.context import env_ctx
from fullfinity.engine.workspace import MAIL_DAILY_CAP_PARAM, MAIL_INTERNAL_ONLY_PARAM, saas_mode
# Before the control plane has pushed an allowance (a workspace provisioned before built-in sending
# existed), the trial allowance applies — never "unlimited".
DEFAULT_DAILY_CAP = 50


def configured() -> bool:
    """Whether this process may send through the built-in service at all."""
    return saas_mode() and bool(get_config("SES_ACCESS_KEY_ID", None) and get_config("SES_REGION", None))


async def sender_address():
    """``mail@<this workspace's host>`` — the address built-in mail is sent from, and where replies
    to it arrive (the Cloud's inbound mail delivers ``*@<host>`` to this workspace). None when the
    workspace's public URL is not known (no host to send as)."""
    host = urlparse(await get_app_config("base_url") or "").hostname
    return f"mail@{host}" if host else None


async def daily_cap() -> int:
    from fullfinity.engine.middleware import get_param

    raw = await get_param(MAIL_DAILY_CAP_PARAM)
    if raw in (None, ""):
        return DEFAULT_DAILY_CAP
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_DAILY_CAP


async def claim_today():
    """Count one email against today's allowance, or refuse it.

    The workspace is told plainly why — a suspended workspace (allowance 0) differs from one that
    has used today's — and the mail stays in the queue's failed state to be resent."""
    cap = await daily_cap()
    if cap == 0:
        raise UserError(t("Sending is paused for this workspace because too many of its emails "
                          "bounced or were reported as spam. Contact support to restore it, or "
                          "connect your own mail server."))
    env = env_ctx.get()
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if await env.valstore("core").hit(f"builtin_mail_sent:{day}", limit=cap, window=2 * 86400):
        raise UserError(t_plural(
            "This workspace has sent its {count} email for today. Sending resumes tomorrow, or "
            "connect your own mail server to send more.",
            "This workspace has sent its {count} emails for today. Sending resumes tomorrow, or "
            "connect your own mail server to send more.",
            count=cap))


async def check_recipients(recipients):
    """Refuse a send that reaches outside the workspace while built-in sending is limited to its
    own internal users (a trial — the control plane pushes it). An internal user is the account a
    seat is counted for (`billable_user_q`): a portal login is not one, so adding outside
    addresses as portal users does not get around it."""
    from email.utils import parseaddr

    from fullfinity.engine.base import elevate, get_model
    from fullfinity.engine.licensing.seats import billable_user_q
    from fullfinity.engine.middleware import get_param

    if (await get_param(MAIL_INTERNAL_ONLY_PARAM)) != "1":
        return
    wanted = {parseaddr(r)[1].strip().lower() for r in recipients or []} - {""}
    # Whoever is sending may not read every account; the check is the workspace's, not theirs.
    with elevate():
        users = await get_model("User").filter(billable_user_q()).all()
    internal = {(u.email or "").strip().lower() for u in users}
    outside = wanted - internal
    if outside:
        raise UserError(t_plural(
            "During the trial, email from this workspace goes only to its own users, and {count} "
            "recipient is not one of them. Connect your own mail server to send to anyone.",
            "During the trial, email from this workspace goes only to its own users, and {count} "
            "recipients are not among them. Connect your own mail server to send to anyone.",
            count=len(outside)))


def _client():
    import boto3

    return boto3.client(
        "sesv2",
        region_name=get_config("SES_REGION"),
        aws_access_key_id=get_config("SES_ACCESS_KEY_ID"),
        aws_secret_access_key=get_config("SES_SECRET_ACCESS_KEY", None),
    )


async def send_raw(raw: bytes, from_address: str, recipients: list):
    """Hand one finished MIME message to SES. Tagged with this workspace's database, so a bounce
    or complaint about it comes back to the workspace that sent it.

    `from_address` is the message's whole From header — "Helplane <mail@helplane.fullfinity.cloud>"
    — never the bare address: SES puts it on the message in place of the From line the message
    carries, so the bare address sent every workspace's mail as "mail"."""
    env = env_ctx.get()
    kwargs = {
        "FromEmailAddress": from_address,
        "Destination": {"ToAddresses": list(recipients)},
        "Content": {"Raw": {"Data": raw}},
        "EmailTags": [{"Name": "workspace", "Value": env.db_name}],
    }
    configuration_set = get_config("SES_CONFIGURATION_SET", None)
    if configuration_set:
        kwargs["ConfigurationSetName"] = configuration_set
    response = await asyncio.to_thread(_client().send_email, **kwargs)
    return response.get("MessageId")
