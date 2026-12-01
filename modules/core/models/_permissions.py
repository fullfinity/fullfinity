# SPDX-License-Identifier: Apache-2.0
"""Shared permission-cache invalidation + targeted client refresh.

A change to a group's membership/implied groups, its access rights (ModelAccess), or a
record rule that references it must both:
  (a) drop the per-db permission/user-registry caches so the next request recomputes
      access (and signal other workers to rebuild theirs), and
  (b) tell the affected users' live tabs to re-fetch their profile (/api/load_profile).

(b) is deliberately *targeted* — a change scoped to a group refreshes only that group's
holders, never every connected client. Go through refresh_permissions(): it invalidates
the caches and pushes the refresh only to the audience you name (users, group holders, or
— for a genuinely global change with no audience — everyone).

It no-ops during a module install/update/uninstall: that path writes security records in
bulk and rebuilds the caches once at the end, so per-row invalidation + a refresh storm
here would be pure waste. The module-op advisory lock (held by module.py for the
operation window, peeked via pg_locks) is the signal.

Underscore-prefixed so it stays out of model discovery (it defines no Model); imported
relatively by the models that mutate permission state.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.websocket import (
    notify_permission_holders,
    notify_permission_users,
    broadcast_permissions_update,
)


async def increment_user_registry_version(db_name: str):
    """Bump the DURABLE user-registry version (params, in this request's transaction) so other
    workers rebuild their access caches on their next transaction. Stored in the DB — not Valkey
    — so the signal is atomic with the permission change and can't be lost on a Valkey restart.
    See engine/cache_version.py."""
    from fullfinity.engine.cache_version import bump_version, USER_REGISTRY_VERSION

    env = env_ctx.get()
    new_version = await bump_version(env.conn, USER_REGISTRY_VERSION)
    from fullfinity.engine.env import Env

    # This worker rebuilt its own user registry in invalidate_permission_caches(); snap its
    # local version up (after commit) so it doesn't redundantly rebuild on its next request.
    async def _sync_local():
        Env._user_registry_versions[db_name] = new_version

    env.after_commit(_sync_local)


async def invalidate_permission_caches(db_name: str):
    """Drop this db's permission/user-registry caches, rebuild locally, and fan the bump out."""
    # FLUSH FIRST. The rebuild below reads sysuser/sysgroup with RAW SQL, and raw SQL does not
    # auto-flush — so a caller that just wrote the very row it is invalidating for (User.update
    # calls refresh_permissions at the end of the write) would rebuild from the PRE-WRITE state
    # and re-cache exactly the value it set out to invalidate. Archiving a login, or flipping
    # `service_account`, then had no effect until some unrelated change happened to rebuild
    # again. Measured: raw row `active=True` while the freshly rebuilt cache still said False.
    await get_model("User").flush()
    await env_ctx.get().build_caches(only_user_registry=True)
    await increment_user_registry_version(db_name)


async def _module_operation_in_progress(db_name: str) -> bool:
    """True while a module install/update/uninstall holds the module-op gate (it writes
    security records in bulk and rebuilds caches once at the end). Peeks the exclusive
    advisory lock via pg_locks on this transaction's connection — correctly self-detects
    the op's own lock, so per-row invalidation stays suppressed for the whole op."""
    from fullfinity.engine import module_op_lock

    try:
        return await module_op_lock.in_progress(env_ctx.get().conn, db_name)
    except Exception:
        return False


async def refresh_permissions(db_name: str, *, user_ids=None, group_ids=None, broadcast: bool = False):
    """Invalidate ``db_name``'s permission caches and push a refresh to the affected tabs.

    Exactly one audience is used, in priority order: ``broadcast`` (everyone — reserve for a
    change with no identifiable audience), then ``user_ids`` (a known user set), then
    ``group_ids`` (the holders of those groups; an empty list falls back to a broadcast).
    No-ops entirely during a module operation (see module note above).
    """
    if await _module_operation_in_progress(db_name):
        return
    await invalidate_permission_caches(db_name)
    if broadcast:
        await broadcast_permissions_update(db_name)
    elif user_ids is not None:
        await notify_permission_users(user_ids)
    elif group_ids is not None:
        await notify_permission_holders(group_ids)
