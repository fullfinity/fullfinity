# SPDX-License-Identifier: Apache-2.0
"""Guard: Wizard views are composed through the same pipeline as Form/List views.

Wizard metadata used to be assembled ad hoc in `_get_wizard_metadata`, returning the
base view's raw arch. That bypassed `resolve_inheritance` + `process_views`, so a
wizard field gated with `visible_setting` still rendered when the config toggle was off
(the client only strips `visible_setting`; it never evaluates it). Wizards now flow
through the real pipeline, so the gating — and inheritance, group/multi-company gating,
embedded-view hydration — applies to them like every other view.

The probe is the `lot` column of the Adjust Quantity grid, gated by
`visible_setting: Q(inventory_use_lots=True)`. It sits inside the wizard's EMBEDDED line
list, so it also pins that the gating reaches hydrated sub-views and not just the
top-level arch.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.api.api import _get_wizard_metadata
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.context import env_ctx, get_model

_MULTI_LOCATION = "inventory_use_multi_locations"
_USE_LOTS = "inventory_use_lots"


def _find_field_props(arch, name, found=None):
    """Every `field` node with this name, anywhere in the composed arch.

    A wizard hydrates more than one sub-view for the same field — the grid's column AND
    the row form a card tap opens — so a first-match search would silently probe whichever
    happened to come first. The gate has to reach all of them.
    """
    found = [] if found is None else found
    if isinstance(arch, dict):
        if arch.get("type") == "field" and arch.get("name") == name:
            found.append(arch.get("properties", {}))
        for value in arch.values():
            _find_field_props(value, name, found)
    elif isinstance(arch, list):
        for item in arch:
            _find_field_props(item, name, found)
    return found


async def _set_param(key: str, value: bool):
    db = env_ctx.get().db_name
    await set_param(key, "true" if value else "false")
    # set_param does not invalidate the process-level params cache that the
    # visible_setting pass reads through, so drop it explicitly.
    params_cache.invalidate(db)


async def _set_multi_location(value: bool):
    await _set_param(_MULTI_LOCATION, value)


async def _untracked_variant():
    ProductVariant = get_model("ProductVariant")
    return await ProductVariant.filter(product__tracking="None").first()


def _first_row(meta):
    rows = meta["defaults"].get("lines") or []
    return rows[0] if rows else None


def _row_at(meta, location):
    """The grid row for `location` — a shared fixture variant can hold stock in several
    warehouses, so row order says nothing about which one a row counts."""
    for row in meta["defaults"].get("lines") or []:
        row_location = row.get("location")
        location_id = row_location.get("id") if isinstance(row_location, dict) else row_location
        if location_id == location.id:
            return row
    return None


class TestWizardVisibleSettingGating(TestCase):
    async def test_gated_field_hidden_when_setting_off(self):
        await _set_param(_USE_LOTS, False)
        meta = await _get_wizard_metadata("AdjustQuantityWizard")
        found = _find_field_props(meta["view"]["arch"], "lot")
        self.assertTrue(found, "lot field must remain present in the composed arch")
        for props in found:
            self.assertEqual(
                props.get("visible"),
                False,
                "every gated lot node must be force-hidden when inventory_use_lots is off",
            )

    async def test_gated_field_shown_when_setting_on(self):
        try:
            await _set_param(_USE_LOTS, True)
            meta = await _get_wizard_metadata("AdjustQuantityWizard")
            found = _find_field_props(meta["view"]["arch"], "lot")
            self.assertTrue(found)
            for props in found:
                self.assertNotEqual(
                    props.get("visible"),
                    False,
                    "lot must not be force-hidden when the setting is on",
                )
        finally:
            await _set_param(_USE_LOTS, False)


class TestWizardGatedRequiredDefault(TestCase):
    """A row's location must be filled even when its picker is gated off, so the confirm
    has a location to record against without the user ever seeing the column."""

    async def test_row_location_populates(self):
        await _set_multi_location(False)
        variant = await _untracked_variant()
        if not variant:
            self.skipTest("no variant fixture")
        meta = await _get_wizard_metadata("AdjustQuantityWizard", {"active_id": variant.id})

        row = _first_row(meta)
        self.assertIsNotNone(row, "the grid must open with a row to count into")
        location = row.get("location")
        self.assertIsNotNone(
            location,
            "the row's location must be defaulted so a hidden picker still resolves",
        )
        # Must be the {id, display_name} object the DataCombo renders — a bare id shows
        # blank in the picker. serialize() produces this because the row holds the record.
        self.assertIsInstance(
            location, dict, f"location must be a hydrated object, got {location!r}"
        )
        self.assertIn("id", location)
        self.assertTrue(
            location.get("display_name"), f"location needs a display_name, got {location!r}"
        )


class TestWizardComputedFieldOnOpen(TestCase):
    """A wizard must open with its values already resolved against the record it was
    opened on — the way a regular form does. Previously the wizard serialized the raw
    `_default_get` dict, so the on-hand figure sat at 0 until the user re-picked the
    location."""

    async def test_row_opens_on_the_current_on_hand(self):
        await _set_multi_location(False)
        Wizard = get_model("AdjustQuantityWizard")
        TransferMove = get_model("TransferMove")

        variant = await _untracked_variant()
        location = await Wizard._get_default_location()
        if not variant or not location:
            self.skipTest("no variant / default location fixture")

        # Put a known on-hand at the default location through the audited path.
        StockLevel = get_model("StockLevel")
        current = await StockLevel.get_loose_quantity(variant, location, None)
        target = 42.0
        await TransferMove.record(
            product_variant=variant,
            quantity=abs(target - current),
            source_location=None if target > current else location,
            dest_location=location if target > current else None,
            move_type="Adjustment",
            origin="Test fixture",
            allow_negative=True,
        )

        meta = await _get_wizard_metadata("AdjustQuantityWizard", {"active_id": variant.id})
        row = _row_at(meta, location)
        self.assertIsNotNone(row, "the grid must open with the variant's quant row")
        self.assertAlmostEqual(
            row.get("current_quantity") or 0.0,
            target,
            places=3,
            msg=(
                "the row must open showing the on-hand it was built from, got "
                f"{row.get('current_quantity')!r}"
            ),
        )
        self.assertAlmostEqual(
            row.get("counted_quantity") or 0.0,
            target,
            places=3,
            msg="the counted cell opens equal to what's on hand so an untouched grid is inert",
        )
