# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise

from fullfinity.engine.base import *


def _bom_is_effective(bom, check_date):
    """A BOM is effective on a date when the date falls within its effectivity
    window. Null bounds mean open-ended (always effective on that side), so a BOM
    with no effectivity set is always effective — that keeps legacy BOMs resolving
    exactly as before."""
    if bom.effective_from and bom.effective_from > check_date:
        return False
    if bom.effective_to and bom.effective_to < check_date:
        return False
    return True


class BomPlm(Model):
    """Adds revision control to the BOM: a version number, a revision state, an
    effectivity window, and links back to the prior revision and the ECO that
    produced it. The ``find_bom`` resolver is extended to prefer the effective,
    non-superseded, highest revision — as a strict superset of the base behavior."""

    __inherit__ = "Bom"

    # Every field below is `clone=False`, and together that is one decision: a duplicate
    # is a NEW bill of materials, not another copy of this one's history.
    #
    # Duplicating a superseded revision was producing a superseded duplicate — archived on
    # arrival, invisible in the list, and claiming to have been replaced by a revision it
    # has nothing to do with. The same applies to the rest of the chain: a clone that keeps
    # `previous_version` inserts itself into a lineage it was never part of, and one that
    # keeps `eco` credits a change order that did not produce it. Cloning drops all of it
    # and each field falls back to its default, so a duplicate starts life as revision 1,
    # Active, with no effectivity window and no ancestry.
    version = Integer(
        default=1,
        readonly=True,
        clone=False,
        description="Version",
        hint="Revision number — bumped by each applied Engineering Change Order.",
    )
    revision_state = Selection(
        # No "Draft": a revision is born Active — applying its ECO is what releases it, and
        # the ECO is where a change is drafted and reviewed. A draft BoM was never produced
        # by anything, and `find_bom` would have resolved one as live had it been.
        choices=["Active", "Superseded"],
        default="Active",
        clone=False,
        description="Revision",
        hint="Active: the current revision.\nSuperseded: replaced by a newer revision.",
    )
    effective_from = Date(
        clone=False,
        description="Effective From",
        hint="First date this revision may be used. Empty = effective immediately.",
    )
    effective_to = Date(
        clone=False,
        description="Effective To",
        hint="Last date this revision may be used. Empty = no end date.",
    )
    previous_version = ManyToOne(
        "Bom",
        related_name="next_versions",
        on_delete="SET NULL",
        clone=False,
        description="Previous Version",
        hint="The revision this one superseded.",
    )
    eco = ManyToOne(
        "EngineeringChangeOrder",
        related_name="produced_boms",
        on_delete="SET NULL",
        clone=False,
        description="Source ECO",
        hint="The Engineering Change Order that produced this revision.",
    )

    @Model.validate("effective_from", "effective_to")
    async def validate_effectivity_window(self):
        """An effectivity window that ends before it starts is effective on no date at all.

        `_bom_is_effective` treats the two bounds independently, so an inverted window is
        not rejected anywhere downstream — it silently matches nothing, and the BoM simply
        stops being resolved with no indication why."""
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValidationError(t(
                "This BoM's effectivity ends on {end}, before it starts on {start}. "
                "A revision that expires before it takes effect can never be used.",
                end=readable_date(self.effective_to), start=readable_date(self.effective_from),
            ))

    async def retire_lapsed_revisions(cls):
        """Daily job: supersede and archive a revision whose successor has taken over.

        An Engineering Change Order applied with a future effective date leaves the prior
        revision in force until that date (its window closes on it). Once the window has
        passed it is history, so it is retired exactly as an immediate apply retires it:
        Superseded, and archived out of the bill-of-materials list. Only a revision that a
        newer one replaced — an end date set by hand on a standalone bill is left alone."""
        # Each bill is judged on its own company's day.
        ended = await cls.filter(
            Q(active=True) & Q(revision_state="Active") & Q(effective_to__lt=D("today"))
        ).all()
        if not ended:
            return 0
        replaced = {
            b.previous_version_id
            for b in await cls.filter(previous_version__in=[b.id for b in ended]).all()
        }
        lapsed = [b for b in ended if b.id in replaced]
        if lapsed:
            await cls.update(list(lapsed), revision_state="Superseded", active=False)
        return len(lapsed)

    async def find_bom(cls, product, product_variant=None, type=None, on_date=None):
        """Resolve the BOM for a product/variant — a strict superset of the base
        resolver. Same variant→template fallback order, but within each step the
        effective, non-superseded, highest revision wins.

        With no PLM data present (version 1, revision Active, no effectivity) this
        returns exactly what the base resolver returned, so non-PLM installs are
        unaffected. ``on_date`` defaults to today.
        """
        filters = {"product": product, "active": True}
        if type:
            filters["type__in"] = list(type) if isinstance(type, (list, tuple, set)) else [type]

        if product_variant:
            bom = await cls._resolve_effective_bom(filters, product_variant, on_date)
            if bom:
                return bom
        return await cls._resolve_effective_bom(filters, None, on_date)

    async def _resolve_effective_bom(cls, filters, product_variant, on_date):
        """Pick the best revision among candidates matching ``filters`` for a
        specific variant (or the template level when ``product_variant`` is None)."""
        if product_variant:
            qs = cls.filter(**filters, product_variant=product_variant)
        else:
            qs = cls.filter(**filters, product_variant__isnull=True)

        # Base order (sequence ASC, id ASC) — so ties below fall back to it.
        candidates = await qs.order_by("sequence ASC", "id ASC").all()
        if not candidates:
            return None

        # Drop superseded revisions; if that empties the pool, keep all (a data
        # state where every revision is superseded should still resolve something).
        pool = [b for b in candidates if b.revision_state != "Superseded"] or candidates

        # Keep only revisions effective on the date; fall back to the pool if none
        # are, so resolution never returns nothing just because of effectivity.
        check_date = on_date or await company_today()
        effective = [b for b in pool if _bom_is_effective(b, check_date)]
        pool = effective or pool

        # Highest version wins. Python's sort is stable, so equal versions keep the
        # base (sequence, id) order — making this identical to the base .first()
        # when all versions are 1.
        pool.sort(key=lambda b: -(b.version or 1))
        return pool[0]
