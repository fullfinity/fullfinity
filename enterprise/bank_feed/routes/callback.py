# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""OAuth/redirect callback for the hosted bank-connect flow.

The aggregator redirects the user's browser here after they authenticate at their bank
(the connect action opened this in a new tab). We finalize the connection under `elevate`
— resolving it by the id in the path, not by the browser session — only while it is waiting
for that return (status Connecting) and only when the browser echoes the single-use nonce
issued for this attempt. Then we render a small self-contained "you can close this tab"
page. The account→journal mapping and the first sync happen back in the app.
"""

import hmac

from fastapi import Request

from fullfinity.engine.base import elevate, elevate_ctx, env_ctx, get_model, logger, t
from fullfinity.engine.controller import Controller, route
from fullfinity.modules.integrations.result_page import close_tab_page as _page


class BankFeedCallbackController(Controller):
    """Public callback (auth="none") — the returning browser may not carry an app
    session, so the connection is resolved by id and proven by the single-use nonce it
    was given when the connect started (`BankFeedConnection.reference`), under elevate."""

    _name = "bank_feed_callback"

    @route("/api/bank_feed/callback/{connection_id}", methods=["GET"], auth="none")
    async def handle_callback(self, request: Request, connection_id: int):
        elevate_ctx.set(True)
        params = dict(request.query_params)
        BankFeedConnection = get_model("BankFeedConnection")

        # Locked for the rest of the request: of two returns racing with the same nonce, the
        # second reads the connection only after the first has burnt it.
        connection = await BankFeedConnection.filter(id=connection_id).select_for_update().first()

        # The echoed nonce is the ONLY thing that ties this browser to the connect attempt a
        # user of the connection's company started: connection ids are sequential, so without
        # it anyone could finish a victim's connection with their own bank grant and feed the
        # victim's books attacker-chosen lines. Required (never "checked if present"), compared
        # in constant time, accepted only while the connection is waiting for exactly this
        # return, and burnt before the provider is called so it can never be replayed. A
        # missing connection answers like a mismatch, so ids can't be probed.
        echoed = params.get("state") or params.get("ref") or ""
        nonce = connection.reference if connection else None
        if (
            not connection
            or connection.status != "Connecting"
            or not nonce
            or not echoed
            or not hmac.compare_digest(echoed.encode(), nonce.encode())
        ):
            return _page(
                t("Couldn't verify the request"),
                t("This link is no longer valid. Please start the connection again."),
                False,
            )
        connection.reference = None
        await connection.save()

        await connection.fetch_related("integration")
        integration = connection.integration
        try:
            with elevate():
                accounts = await integration.finalize_bank_link(connection, params)
                await _upsert_accounts(connection, accounts or [])
                # The provider set its tokens / external ids on the record during finalize;
                # persist them WITH the status — a connection read back as Connected with no
                # access token fails every sync after it.
                connection.status = "Connected"
                connection.error_message = None
                await connection.save()
        except Exception as exc:
            logger.exception("bank feed: finalize failed for connection %s", connection_id)
            connection.mark_error(str(exc)[:500])
            await connection.save()
            return _page(
                t("Connection failed"),
                t("We couldn't finish connecting your bank: {error}", error=str(exc)[:200]),
                False,
            )

        return _page(
            t("Bank connected"),
            t("Your bank is connected. Close this tab and map each account to a journal in Fullfinity."),
            True,
        )


async def _upsert_accounts(connection, account_dicts):
    """Create/refresh the feed accounts discovered under a connection, dedup on the
    provider account id, and auto-map each to a matching journal when unambiguous."""
    BankFeedAccount = get_model("BankFeedAccount")
    Currency = get_model("Currency")
    for acc in account_dicts:
        ext = acc.get("external_id")
        if not ext:
            continue
        currency_id = None
        if acc.get("currency"):
            # Inactive included: a currency is inactive until a business first uses it, and
            # an account the bank holds in one is exactly how it comes to be used. Filtering
            # them out dropped the currency of every account not in an enabled one.
            cur = await Currency.filter(name=acc["currency"]).include_archived().first()
            currency_id = cur.id if cur else None
        vals = {
            "name": acc.get("name") or acc.get("iban") or ext,
            "iban": acc.get("iban"),
            "account_number": acc.get("mask") or acc.get("account_number"),
            "account_type": acc.get("type"),
            "balance": acc.get("balance"),
        }
        if currency_id:
            vals["currency"] = currency_id
        existing = await BankFeedAccount.filter(connection=connection, external_id=str(ext)).first()
        if existing:
            await existing.update(**vals)
            account = existing
        else:
            created = await BankFeedAccount.create(
                connection=connection.id, external_id=str(ext), **vals
            )
            account = created[0]
        await account._auto_map_journal()
