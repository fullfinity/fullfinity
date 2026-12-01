# SPDX-License-Identifier: Apache-2.0
"""Guard: every Wizard view composes through the standard view pipeline.

Wizard metadata (`_get_wizard_metadata`) now runs each wizard view through
`resolve_inheritance` + `process_views` — the same pipeline Form/List views use —
instead of returning the base view's raw arch. That is what gives wizards view
inheritance, field-level group / multi-company gating, embedded-view hydration and
`visible_setting` config gating.

This guard composes every installed Wizard view the same way and fails if any raises
or yields an empty arch. In a full-suite run it covers every wizard in the product
(including those that embed List sub-views, which exercise embedded-view hydration).
It works on the view arch only — not `_default_get` — so it isolates the composition
change from per-wizard default resolution (which the app always calls with context).
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model
from fullfinity.engine.action_builder import resolve_inheritance, process_views


class TestAllWizardViewsCompose(TestCase):
    async def test_every_wizard_view_composes(self):
        UiView = get_model("UiView")
        # Covers whatever wizards the current install has — broad in a full-suite run,
        # vacuously fine in a scoped run that installs no wizard-owning module.
        wizard_views = await UiView.filter(
            type="Wizard", inherited_view__isnull=True
        ).all()

        failures = []
        for wv in wizard_views:
            try:
                resolved = await resolve_inheritance(wv)
                arch, _fields = await process_views(
                    resolved.arch, view_model=wv.model, view_type=resolved.type
                )
                if not arch:
                    failures.append(f"{wv.identifier} ({wv.model}): composed to empty arch")
            except Exception as exc:  # noqa: BLE001 - report which wizard broke
                failures.append(f"{wv.identifier} ({wv.model}): {exc!r}")

        self.assertEqual(
            failures,
            [],
            "Wizard views failed to compose through resolve_inheritance/process_views: "
            + "; ".join(failures),
        )
