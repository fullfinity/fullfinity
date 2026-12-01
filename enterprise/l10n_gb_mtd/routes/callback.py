# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Where the browser lands after granting (or refusing) HMRC access.

The broker sends it here with the state this company's sign-in started with and a single-use
handoff. Public (the returning tab may carry no session), so the company is resolved by the id
in the path and proven by the nonce — a mismatch answers like a missing company. The page it
renders is self-contained; the user closes it and carries on in the app.
"""

import hmac

from fastapi import Request

from fullfinity.engine.base import as_company, elevate, elevate_ctx, get_model, logger, t
from fullfinity.engine.controller import Controller, route
from fullfinity.modules.integrations.result_page import close_tab_page as _page


class HmrcConnectCallback(Controller):
    _name = "l10n_gb_mtd_callback"

    @route("/api/l10n_gb_mtd/connected/{company_id}", methods=["GET"], auth="none")
    async def connected(self, request: Request, company_id: int):
        elevate_ctx.set(True)
        params = dict(request.query_params)
        company = await get_model("Company").filter(id=company_id).first()
        if company is None:
            return _page(t("Couldn't verify the request"),
                         t("This link is no longer valid. Please start the connection again."), False)
        try:
            with elevate(), as_company(company.id):
                integration = await get_model("Integration").hmrc()
                if params.get("error"):
                    # Ends the attempt only when it IS this attempt: the route is public and
                    # company ids are sequential, so an unchecked `?error=` let anyone abort
                    # every company's in-flight connect.
                    nonce, state = integration.hmrc_connect_nonce, params.get("state") or ""
                    if not nonce or not state or not hmac.compare_digest(nonce.encode(), state.encode()):
                        return _page(t("Couldn't verify the request"),
                                     t("This link is no longer valid. Please start the connection again."), False)
                    integration.hmrc_connect_nonce = None
                    await integration.save()
                    return _page(t("HMRC access not granted"),
                                 t("No access was given, so nothing changed. You can connect again at any time."),
                                 False)
                await integration.finish_hmrc_connect(params.get("state"), params.get("handoff"))
        except Exception as exc:
            logger.warning("HMRC connect failed for company %s: %s", company_id, exc)
            return _page(t("Connection failed"), str(exc)[:300], False)
        return _page(t("Connected to HMRC"),
                     t("{company} can now file its VAT returns. Close this tab and return to Fullfinity.",
                       company=company.display_name), True)
