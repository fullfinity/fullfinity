# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The install's side of the HMRC sign-in broker on fullfinity.com.

HMRC grants production access to one application — ours — and its client secret cannot ship
inside an install, so the OAuth steps that need it run on our server: starting the sign-in
(the redirect HMRC returns to is registered to us), exchanging the code, and refreshing a
token. Every other call goes from the install straight to HMRC with the token it holds.

The calls go through `vendor_service`, which attaches the install's licence; the broker serves
licensed installs only and hands a sign-in's tokens back only to the install that started it.

Contract (JSON over HTTPS; every body also carries `licence`):
- POST /api/hmrc/connect {environment, return_url, state} → {authorize_url}
- POST /api/hmrc/redeem {handoff} → {access_token, refresh_token, expires_in}
- POST /api/hmrc/refresh {environment, refresh_token} → {access_token, refresh_token, expires_in}
- a refusal answers 4xx {error, error_description}.
"""

from fullfinity.engine.vendor_service import VendorServiceError as BrokerError
from fullfinity.engine.vendor_service import post

__all__ = ["BrokerError", "start", "redeem", "refresh"]


async def start(environment, return_url, state):
    data = await post("/api/hmrc/connect", {"environment": environment, "return_url": return_url, "state": state})
    return data["authorize_url"]


async def redeem(handoff):
    return await post("/api/hmrc/redeem", {"handoff": handoff})


async def refresh(environment, refresh_token):
    return await post("/api/hmrc/refresh", {"environment": environment, "refresh_token": refresh_token})
