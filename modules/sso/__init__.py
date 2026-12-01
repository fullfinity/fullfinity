# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """On a managed tenant/instance, seed the "Login with Fullfinity" provider from the box's config
    (``SSO_FULLFINITY_ISSUER`` / ``SSO_FULLFINITY_CLIENT_ID`` / ``SSO_FULLFINITY_PUBLIC``, injected by
    the platform's env) — the record form of what used to be baked-in ``OIDC_CLIENT_*`` env. Idempotent
    (upsert by slug). A deployment with those unset (any ordinary self-hosted install) seeds nothing, so
    the login page is unchanged until an admin adds a provider in Settings → Single Sign-On."""
    from fullfinity.engine.config import get_config

    issuer = get_config("SSO_FULLFINITY_ISSUER", "")
    client_id = get_config("SSO_FULLFINITY_CLIENT_ID", "")
    if not (issuer and client_id):
        return
    public = str(get_config("SSO_FULLFINITY_PUBLIC", "true")).lower() in ("true", "1", "yes")
    await get_model("IdentityProvider").ensure_fullfinity_provider(
        issuer, client_id, is_public=public, jit=True)
