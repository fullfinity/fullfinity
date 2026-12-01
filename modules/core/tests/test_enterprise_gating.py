# SPDX-License-Identifier: Apache-2.0
"""Guard: the hardcoded enterprise gate lists must cover everything shipped under
fullfinity/enterprise/ — both halves.

Gating keys on HARDCODED lists compiled into the engine — that's the security boundary (a
self-hoster can't edit the binary, and both lists key on an intrinsic name so moving or
renaming files can't make something free). The one risk is a DEV shipping a new enterprise
thing and forgetting to list it. These tests catch exactly that, for each half:

  * `_ENTERPRISE_MODULES` — data ownership. Whose records, whose fields.
  * `_ENTERPRISE_CAPABILITIES` — renderer names. Whose view type, whose client action.

The second half exists because the first answers the wrong question for a renderer. A custom
module can declare `type: Gantt` against its OWN free model, read and write nothing licensed,
and be handed the real enterprise component — the data gate never fires because no enterprise
record is touched. The capability list closes that, and this test is what keeps it complete.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.licensing import (
    _ENTERPRISE_MODULES,
    _ENTERPRISE_CAPABILITIES,
    discover_enterprise_dir_modules,
    discover_enterprise_dir_capabilities,
)

# View types an enterprise module may declare WITHOUT them being licensed capabilities: the
# shared rendering vocabulary every module speaks. A `Form` in an enterprise module is a form,
# not a feature — the records behind it are what's licensed, and the data gate owns that.
#
# Written out rather than derived from "types free modules happen to use". Deriving it would
# make the guard evaporate in the one case it matters: the day a free module first declares
# `type: Gantt`, Gantt would become "shared vocabulary" and silently stop being flagged. Both
# lists are explicit, so widening either is a diff a reviewer sees.
#
# `Map` is the live example of why this list is not just "types nobody enterprise uses": the Map
# view is free and its only current declaration happens to sit in an enterprise module. Gating
# it would remove a free capability, which is the failure mode the whole gate exists to avoid.
_SHARED_VIEW_VOCABULARY = frozenset(
    [
        "Calendar",
        "Chart",
        "Dashboard",
        "Designer",
        "Form",
        "Kanban",
        "List",
        "Map",
        "OrgChart",
        "PortalDetail",
        "PortalList",
        "Pivot",
        "Search",
        "Tree",
        "Wizard",
    ]
)


class TestEnterpriseGateCompleteness(TestCase):
    async def test_every_enterprise_dir_module_is_gated(self):
        on_disk = discover_enterprise_dir_modules()
        missing = sorted(on_disk - set(_ENTERPRISE_MODULES))
        self.assertEqual(
            missing,
            [],
            f"These modules live in fullfinity/enterprise/ but are NOT in _ENTERPRISE_MODULES "
            f"(so they'd ship UNGATED): {missing}. Add them to "
            f"fullfinity/engine/licensing/_modules.py.",
        )

    async def test_every_enterprise_capability_is_gated(self):
        """A view type or client action declared under enterprise/ must be either gated or
        explicitly declared shared vocabulary. Silence is not an option for a third state."""
        declared = discover_enterprise_dir_capabilities()
        unaccounted = sorted(declared - set(_ENTERPRISE_CAPABILITIES) - _SHARED_VIEW_VOCABULARY)
        self.assertEqual(
            unaccounted,
            [],
            f"These view types / client actions are declared by modules under "
            f"fullfinity/enterprise/ but are neither in _ENTERPRISE_CAPABILITIES nor in this "
            f"test's _SHARED_VIEW_VOCABULARY: {unaccounted}.\n"
            f"If the name is an enterprise RENDERER, add it to _ENTERPRISE_CAPABILITIES in "
            f"fullfinity/engine/licensing/_modules.py — otherwise it ships UNGATED and any "
            f"custom module can declare it against its own free model.\n"
            f"If it is shared rendering vocabulary that free modules may also use, add it to "
            f"_SHARED_VIEW_VOCABULARY here and say why.",
        )

    async def test_gated_capabilities_are_not_used_by_free_modules(self):
        """Gating a name that a FREE module declares would remove a free feature — the exact
        failure mode the module half is careful to avoid. Nothing currently does; this keeps it
        that way, and would fail before such a change reached a customer."""
        import os
        import yaml

        modules_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        )
        collisions = {}
        for dirpath, dirnames, filenames in os.walk(modules_dir):
            dirnames[:] = [d for d in dirnames if not d.startswith((".", "__"))]
            for filename in filenames:
                if not filename.endswith((".yaml", ".yml")):
                    continue
                path = os.path.join(dirpath, filename)
                try:
                    with open(path) as fh:
                        records = yaml.safe_load(fh)
                except Exception:
                    continue
                if not isinstance(records, list):
                    continue
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    if record.get("data_type") == "UiView":
                        name = record.get("type")
                    elif record.get("data_type") == "WindowAction":
                        name = record.get("client_action")
                    else:
                        continue
                    if isinstance(name, str) and name in _ENTERPRISE_CAPABILITIES:
                        collisions.setdefault(name, set()).add(os.path.relpath(path, modules_dir))

        self.assertEqual(
            collisions,
            {},
            f"These gated capabilities are declared by FREE modules under fullfinity/modules/: "
            f"{ {k: sorted(v) for k, v in collisions.items()} }. Gating them removes a free "
            f"feature from every unlicensed install. Either the module is misplaced or the name "
            f"does not belong in _ENTERPRISE_CAPABILITIES.",
        )
