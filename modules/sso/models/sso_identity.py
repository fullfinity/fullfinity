# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SsoIdentity(Model):
    """A link between a local User and their identity at an external provider.

    One per (provider, external subject). Established on first login (or JIT) and used on every
    subsequent login to resolve the same local account. Keying on the provider's stable `subject`
    (not email) means a user keeping their account when they change email address still resolves."""

    _verbose_name = "SSO Identity"
    _name_field = "email"

    user = ManyToOne("User", related_name="sso_identities", required=True, on_delete="CASCADE",
                     description="User")
    provider = ManyToOne("IdentityProvider", related_name="identities", on_delete="CASCADE",
                         description="Provider")
    issuer = Char(max_length=255, index=True, description="Issuer",
                  hint="The provider's issuer/id at authentication time.")
    subject = Char(max_length=255, index=True, description="Subject",
                   hint="The provider's stable user id (the OIDC `sub`).")
    email = Char(max_length=255, description="Email")
