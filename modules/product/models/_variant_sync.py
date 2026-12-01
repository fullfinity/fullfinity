# SPDX-License-Identifier: Apache-2.0
"""Re-entrancy guard for the single-variant ⇄ template field sync.

`Product.update` pushes shared-field edits down to its sole variant, and
`ProductVariant.update` pushes them back up to the template. Each of those nested
updates must NOT trigger the opposite sync again, or the two would echo forever.

A ContextVar set with `set()`/`reset(token)` around the nested update scopes the
guard to exactly that call — unlike stashing a flag on the context, which leaks past
the update and suppresses the next legitimate sync.
"""
from contextvars import ContextVar

variant_sync_guard: ContextVar[bool] = ContextVar(
    "product_variant_sync_guard", default=False
)
