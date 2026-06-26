from datetime import date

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

    version = Integer(
        default=1,
        readonly=True,
        description="Version",
        hint="Revision number — bumped by each applied Engineering Change Order.",
    )
    revision_state = Selection(
        choices=["Draft", "Active", "Superseded"],
        default="Active",
        description="Revision",
        hint="Active: the current revision. Superseded: replaced by a newer revision.",
    )
    effective_from = Date(
        description="Effective From",
        hint="First date this revision may be used. Empty = effective immediately.",
    )
    effective_to = Date(
        description="Effective To",
        hint="Last date this revision may be used. Empty = no end date.",
    )
    previous_version = ManyToOne(
        "Bom",
        related_name="next_versions",
        on_delete="SET NULL",
        description="Previous Version",
        hint="The revision this one superseded.",
    )
    eco = ManyToOne(
        "EngineeringChangeOrder",
        related_name="produced_boms",
        on_delete="SET NULL",
        description="Source ECO",
        hint="The Engineering Change Order that produced this revision.",
    )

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
            filters["type"] = type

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
        check_date = on_date or date.today()
        effective = [b for b in pool if _bom_is_effective(b, check_date)]
        pool = effective or pool

        # Highest version wins. Python's sort is stable, so equal versions keep the
        # base (sequence, id) order — making this identical to the base .first()
        # when all versions are 1.
        pool.sort(key=lambda b: -(b.version or 1))
        return pool[0]
