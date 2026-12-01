# SPDX-License-Identifier: Apache-2.0
"""What the cost engine is doing right now — shared by the CostLayer fragments.

Not a model (``_`` prefix keeps it out of model discovery).

- ``current_move``: the TransferMove whose layers are being written. Every change it makes
  to an open layer's remaining quantity or value is recorded against it
  (`CostPoolChange`), and every layer written while it is in force belongs to it — so a
  back-dated movement can later undo exactly what this move did to the pool.
- ``replaying``: True while a back-dated movement re-costs itself and the moves recorded
  after it. The engine then reads "what was on hand" from the movements in date order
  rather than from the stock levels, which already hold everything up to today.
"""
from contextlib import contextmanager
from contextvars import ContextVar

current_move: ContextVar = ContextVar("costing_current_move", default=None)
replaying: ContextVar[bool] = ContextVar("costing_replaying", default=False)
# The back-dated move that started a replay. It is recorded but has not reached the stock
# levels yet (`TransferMove.record` values a move before it updates them), so a balance read
# from the levels must not count it as already applied.
pending_move: ContextVar = ContextVar("costing_pending_move", default=None)
# The value-only layer of a value adjustment being folded in (`CostLayer.
# apply_value_adjustment`): each change it makes to an open layer is recorded as ITS change,
# so a re-split can take exactly those back out.
current_adjustment: ContextVar = ContextVar("costing_current_adjustment", default=None)


@contextmanager
def recording(move, replay=False):
    """Attribute pool changes and new layers to ``move`` (and mark a replay) inside."""
    move_token = current_move.set(move)
    replay_token = replaying.set(replay)
    try:
        yield
    finally:
        replaying.reset(replay_token)
        current_move.reset(move_token)
