# SPDX-License-Identifier: Apache-2.0
"""The `__inherit__` extension of `OrmEngineOverride` — see `overrides.py`."""

from fullfinity.engine.base import *


class OrmEngineOverrideExt(Model):
    __inherit__ = "OrmEngineOverride"

    note = Char(max_length=255, description="Note")
