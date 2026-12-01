# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Shared staging for the access tests.

Underscore-prefixed so the runner does not mistake it for a test file.
"""
from fullfinity.engine.base import get_model

# A group that exists only for these tests. Deliberately NOT combined with `core_internal`:
# that group carries grants of its own, and a role inheriting them would not be read-only —
# which would make every assertion about a read-only connection vacuous.
READER_GROUP = "mcp_test_reader_group"


async def reader_only_group():
    """A group granted read on one model and nothing else. Staged elevated, as fixtures are."""
    Group = get_model("Group")
    ModelAccess = get_model("ModelAccess")
    ModelRegistry = get_model("ModelRegistry")

    group = await Group.filter(identifier=READER_GROUP).first()
    if not group:
        group = (await Group.create(name="MCP Reader (test)", identifier=READER_GROUP))[0]

    contact = await ModelRegistry.filter(name="Contact").first()
    existing = await ModelAccess.filter(group=group.id, model=contact.id).first()
    if not existing:
        await ModelAccess.create(
            name="MCP Reader Contact (test)",
            model=contact.id,
            group=group.id,
            read_perm=True,
            write_perm=False,
            create_perm=False,
            delete_perm=False,
        )
    return group
