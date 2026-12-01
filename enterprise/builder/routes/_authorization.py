# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Who may drive the Builder.

The Builder edits the application itself — models, fields, views, menus, actions and the
access rights on all of them. Its own models are granted to `core_admin` alone, which is
the right answer, and the ORM enforces it on every route that goes through the ORM
normally.

Several routes do not. They wrap their work in `elevate()` because they touch framework
records (`UiMenu`, `UiView`, `WindowAction`, `ModelAccess`) that a caller has no business
holding grants on individually — and `elevate()` lifts exactly the check that was standing
in for authorization. The route's own `auth="internal"` then means *any employee*, so the
access-rights endpoints let anyone grant themselves anything, and the menu and action
endpoints let anyone rewrite navigation for everybody.

The elevation is correct; what was missing is the authorization it presumed. This asks the
question up front, once, in the terms the app itself uses: the Builder is an administrator's
tool, so its caller must be an administrator. Route-level rather than model-level because
that is the layer the bypass lives at — an ACL cannot re-assert itself inside `elevate()`.
"""

from fullfinity.engine.base import AccessError, t
from fullfinity.engine.context import env_ctx

# The group the Builder's own models are granted to. Keyed by identifier, so renaming the
# group's display label cannot silently open the door.
_BUILDER_ADMIN_GROUP = "core_admin"


def assert_builder_admin() -> None:
    """Refuse a Builder request from a non-administrator.

    Call FIRST in every Builder route — including the read-only ones. A listing of every
    group, of a model's access rights, or of the menu tree is a map of the install's
    security configuration; handing that to any employee is a smaller problem than letting
    them edit it, not a different one.
    """
    env = env_ctx.get()
    user_access = env.user_registry.get(env.user_id) or {}
    if _BUILDER_ADMIN_GROUP not in set(user_access.get("group_names", [])):
        raise AccessError(t("Only an administrator can use the Builder."))
