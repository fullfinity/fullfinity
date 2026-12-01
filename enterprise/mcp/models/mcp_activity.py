# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


class McpActivity(Model):
    """One tool call an assistant made, and how it ended.

    `created_by` already names the service account, so who acted is never in question. What
    it cannot record is what was ASKED — and that is the only artefact that answers "the
    assistant did something strange", because the arguments are where a wrong filter, a
    wrong record or a wrong action is visible. A row written per call, reads included:
    reading is how a workspace leaks, so a read is exactly as worth recording as a write.

    Written outside the caller's transaction (see `record`) — an action that raises still
    rolls its own work back, and the attempt must survive that rollback or the log would
    hold only the calls that succeeded.
    """

    _verbose_name = "Assistant Activity"
    _name_field = "tool"

    tool = Char(
        max_length=64,
        required=True,
        index=True,
        description="Tool",
        hint="The capability the assistant reached for.",
    )
    arguments = JSON(
        description="Arguments",
        hint="Exactly what the assistant asked for, as it asked for it.",
    )
    model_name = Char(
        max_length=128,
        index=True,
        description="Record Type",
        hint="Stored by name rather than as a link: the log has to stay readable after a "
             "module is uninstalled and its model is gone.",
    )
    record_id = Integer(nullable=True, description="Record")
    outcome = Selection(
        choices=["Succeeded", "Refused", "Failed"],
        required=True,
        index=True,
        description="Outcome",
        hint="Refused is the assistant being told no — an unknown field, a record it may not "
             "see. Failed is this system going wrong.",
    )
    detail = Text(
        description="Detail",
        hint="What was refused, or what went wrong. Empty on success.",
    )
    api_key = ManyToOne(
        "UserApiKey",
        related_name="mcp_activity",
        on_delete="SET NULL",
        description="Key",
        hint="The API key presented. Empty when a person connected the assistant by "
             "signing in — the Client then says which assistant it was.",
    )
    client = ManyToOne(
        "McpClient",
        related_name="activity",
        on_delete="SET NULL",
        description="Client",
        hint="The assistant a person signed in through. Empty for an API key.",
    )
    duration_ms = Integer(nullable=True, description="Took (ms)")
    company = ManyToOne(
        "Company",
        related_name="mcp_activity",
        on_delete="CASCADE",
        description="Company",
        # A log entry belongs to the company whose data was reached, which is the company
        # the key's account acts for.
        default=lambda self: get_user_company(self),
    )

    async def record(cls, *, tool, arguments, outcome, model_name=None, record_id=None,
                     detail=None, api_key_id=None, client_id=None, duration_ms=None):
        """Write one entry, and never let writing it break the call it describes.

        Elevated because the acting account is deliberately narrow — a key granted nothing
        but read on Contact has no business holding a create grant on the audit log, and
        requiring one would mean the narrowest keys were the least logged.

        Swallows its own failures: a full disk or a migration mid-flight must not turn a
        working tool call into an error the assistant reports back to a customer. The
        exception still reaches the log file, where it is a bug someone can fix.
        """
        try:
            with elevate():
                await cls.create(
                    tool=tool,
                    arguments=arguments,
                    outcome=outcome,
                    model_name=model_name,
                    record_id=record_id,
                    detail=(detail or "")[:2000] or None,
                    api_key=api_key_id,
                    client=client_id,
                    duration_ms=duration_ms,
                )
        except Exception:
            logger.exception("Could not record MCP activity for tool %s", tool)

    async def cron_prune(cls):
        """Drop entries past each company's retention window.

        Retention is `company_scoped`, so the answer differs per company and the sweep has
        to ask each one for its own — a single global cut would apply whichever company
        happened to resolve first to everybody's data.
        """
        Company = get_model("Company")
        Integration = get_model("Integration")
        removed = 0
        with elevate():
            companies = await Company.filter().all()
            for company in companies:
                with as_company(company.id):
                    integration = await Integration.filter(
                        Q(identifier="mcp")
                    ).first()
                    days = integration.mcp_retention_days if integration else 90
                    if not days:
                        continue  # 0 means keep everything
                    cutoff = datetime.utcnow() - timedelta(days=days)
                    stale = await cls.filter(
                        Q(company=company.id) & Q(created_date__lt=cutoff)
                    ).all()
                    if stale:
                        removed += len(stale)
                        await cls.delete(stale)
        logger.info("Pruned %s MCP activity entries", removed)
