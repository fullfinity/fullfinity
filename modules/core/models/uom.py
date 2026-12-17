# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class UoM(Model):
    _verbose_name = "Unit of Measure"
    name = Char(max_length=50, description="Unit of Measure", required=True, translate=True)
    active = Boolean(default=True, description="Active")
    category = ManyToOne(
        "UoMCategory",
        related_name="uoms",
        description="UoM Category",
        on_delete="SET NULL",
    )
    factor = Float(
        default=1.0,
        description="Conversion Factor",
        hint="Factor to convert FROM this UoM TO the base UoM. E.g., Dozen has factor=12 (1 dozen = 12 units)",
    )
    rounding = Float(
        default=0.001,
        precision=6,
        description="Rounding Precision",
        hint="Rounding factor for quantities (e.g., 1 for whole numbers, 0.01 for 2 decimals, 0.001 for 3 decimals)",
    )
    is_base_uom = Boolean(default=False, description="Base UoM")

    async def create(cls, records):
        for record in records:
            cls._check_factor(record.get("factor"))
            if record.get("is_base_uom") and record.get("category"):
                cat = record["category"]
                cat_id = cat.id if hasattr(cat, "id") else cat
                existing = await cls.filter(category=cat_id, is_base_uom=True).first()
                if existing:
                    raise ValidationError(
                        t(
                            "Category already has a base UoM: '{name}'. "
                            "Only one base UoM is allowed per category.",
                            name=existing.name,
                        )
                    )
        result = await super().create(records)
        await cls._check_precision(result)
        return result

    async def update(cls, records, **vals):
        cls._check_factor(vals.get("factor"))
        # Check if the record will be a base UoM after update
        setting_base = vals.get("is_base_uom")
        changing_category = "category" in vals
        if setting_base or (changing_category and setting_base is not False):
            for record in records:
                will_be_base = setting_base if setting_base is not None else record.is_base_uom
                if not will_be_base:
                    continue
                if changing_category:
                    cat = vals["category"]
                    cat_id = cat.id if hasattr(cat, "id") else cat
                else:
                    await record.fetch_related("category")
                    cat_id = record.category.id if record.category else None
                if cat_id:
                    existing = await cls.filter(category=cat_id, is_base_uom=True).exclude(id=record.id).first()
                    if existing:
                        raise ValidationError(
                            t(
                                "Category already has a base UoM: '{name}'. "
                                "Only one base UoM is allowed per category.",
                                name=existing.name,
                            )
                        )
        # The base roundings before the write: a base change refuses only what it BREAKS,
        # never a unit that was already too coarse (an upgrade replaying an older fix to the
        # base must not be refused for a unit it does not touch).
        before = {record.id: record.rounding for record in records if record.is_base_uom}
        result = await super().update(records, **vals)
        if {"rounding", "factor", "category", "is_base_uom"} & set(vals):
            await cls._check_precision(records, base_rounding_before=before)
        return result

    async def _check_precision(cls, records, base_rounding_before=None):
        """Refuse a rounding too coarse to hold one of the category's base unit.

        Stock is counted in the base unit and converted into larger ones wherever a document
        is written in them, so a larger unit has to be able to say "one base unit". Dozens
        rounding to whole dozens cannot: 22 units became 2 Dozens on a pick (inventing two)
        and a 2-unit shortfall rounded to 0 Dozens (losing it), with nothing raised. The
        bound is one base unit — or the base's own step, when that is coarser — expressed in
        this unit: `max(base.rounding, 1) / factor` (Dozens: 1/12). Finer precision than a
        whole base unit is the base's business; the default 0.001 on both sides passes.

        Checks the units written; when one of them is the base, every unit of its category
        that the base's change pushed out of bound. A unit that was already out of bound is
        left to its own next edit.
        """
        base_rounding_before = base_rounding_before or {}
        category_ids = set()
        for record in records:
            await record.fetch_related("category")
            if record.category:
                category_ids.add(record.category.id)
        if not category_ids:
            return
        written = {record.id for record in records}
        units = await cls.filter(category__in=list(category_ids)).all()
        by_category = {}
        for unit in units:
            by_category.setdefault(unit.category_id, []).append(unit)
        for members in by_category.values():
            base = next((unit for unit in members if unit.is_base_uom), None)
            if not base or not base.rounding:
                continue
            base_written = base.id in written
            for unit in members:
                if unit.is_base_uom or not unit.rounding or unit.factor <= 0:
                    continue
                if unit.id not in written:
                    if not base_written:
                        continue
                    previous = base_rounding_before.get(base.id)
                    if previous and unit.rounding > (max(previous, 1.0) / unit.factor) * (1 + 1e-9):
                        continue  # already out of bound before this write
                finest = max(base.rounding, 1.0) / unit.factor
                if unit.rounding > finest * (1 + 1e-9):
                    raise ValidationError(
                        t(
                            "'{unit}' rounds to {rounding}, which cannot hold one {base}. "
                            "Quantities converted into {unit} would be rounded up or lost. "
                            "Set its rounding to {finest} or finer.",
                            unit=unit.name,
                            rounding=unit.rounding,
                            base=base.name,
                            finest=f"{finest:g}",
                        )
                    )

    def _check_factor(cls, factor):
        """Refuse a factor that cannot convert: zero divides by nothing and a negative one
        turns every quantity's sign."""
        if factor is not None and float(factor) <= 0:
            raise ValidationError(t("A conversion factor must be greater than zero."))

    def _conversion_factor(self) -> float:
        """The factor to convert with, refusing one saved before the write check existed.

        A zero factor used to be read as 1.0, so a unit set up wrongly converted 1:1 and
        every quantity in it was silently wrong. Raising names the unit to fix instead."""
        if self.factor <= 0:
            raise UserError(
                t(
                    "The unit '{name}' has a conversion factor of {factor}; set it above zero.",
                    name=self.name,
                    factor=self.factor,
                )
            )
        return self.factor

    def round_qty(self, qty: float, method: str = "HALF_UP") -> float:
        """Round a quantity according to this UoM's rounding precision.

        Args:
            qty: The quantity to round
            method: 'HALF_UP' (default), 'UP' or 'DOWN' — 'UP' for a quantity that must be
                met in full, such as a component an order needs: a twelfth of a part counted
                in whole Units is one part, never none.

        Returns:
            Rounded quantity
        """
        if not self.rounding or self.rounding == 0:
            return qty
        return round_float(qty, rounding=self.rounding, method=method)

    def convert_to_base(self, qty: float, round_result: bool = True) -> float:
        """Convert a quantity from this UoM to the base UoM of its category.

        Example: 2 dozen -> 24 units (factor=12)

        Args:
            qty: Quantity in this UoM
            round_result: Whether to round the result (default True)

        Returns:
            Quantity in base UoM
        """
        result = qty * self._conversion_factor()
        return self.round_qty(result) if round_result else result

    def convert_from_base(self, qty: float, round_result: bool = True) -> float:
        """Convert a quantity from base UoM to this UoM.

        Example: 24 units -> 2 dozen (factor=12)

        Args:
            qty: Quantity in base UoM
            round_result: Whether to round the result (default True)

        Returns:
            Quantity in this UoM
        """
        result = qty / self._conversion_factor()
        return self.round_qty(result) if round_result else result

    async def convert(self, qty: float, to_uom: "UoM", round_result: bool = True) -> float:
        """Convert a quantity from this UoM to another UoM.

        Both UoMs must be in the same category. Conversion goes through the base UoM:
        source UoM -> base UoM -> target UoM

        Example: 1 dozen -> 12 units -> 12000 grams (if unit = 1000g)

        Args:
            qty: Quantity in this UoM
            to_uom: Target UoM
            round_result: Whether to round the result using target UoM's rounding

        Returns:
            Quantity in target UoM

        Raises:
            UserError: If UoMs are not in the same category
        """
        if self.id == to_uom.id:
            return self.round_qty(qty) if round_result else qty

        # Validate same category
        await self.fetch_related("category")
        await to_uom.fetch_related("category")

        if self.category and to_uom.category:
            if self.category.id != to_uom.category.id:
                raise UserError(
                    t(
                        "Cannot convert between '{from_uom}' ({from_category}) "
                        "and '{to_uom}' ({to_category}). "
                        "UoMs must be in the same category.",
                        from_uom=self.name,
                        from_category=self.category.name,
                        to_uom=to_uom.name,
                        to_category=to_uom.category.name,
                    )
                )
        elif self.category or to_uom.category:
            # One has category, one doesn't - incompatible
            raise UserError(
                t(
                    "Cannot convert between '{from_uom}' and '{to_uom}'. Both UoMs must be in the same category.",
                    from_uom=self.name,
                    to_uom=to_uom.name,
                )
            )

        # Convert: this UoM -> base -> target UoM
        base_qty = self.convert_to_base(qty, round_result=False)
        result = to_uom.convert_from_base(base_qty, round_result=False)

        return to_uom.round_qty(result) if round_result else result

    async def is_compatible(self, other_uom: "UoM") -> bool:
        """Check if this UoM is compatible with another (same category).

        Args:
            other_uom: The other UoM to check compatibility with

        Returns:
            True if both UoMs are in the same category (or both have no category)
        """
        if not other_uom:
            return False

        await self.fetch_related("category")
        await other_uom.fetch_related("category")

        if self.category and other_uom.category:
            return self.category.id == other_uom.category.id
        elif not self.category and not other_uom.category:
            return True  # Both have no category - considered compatible
        return False


class UoMCategory(Model):
    _verbose_name = "UoM Category"
    name = Char(max_length=255, description="UoM Category Name", translate=True)
    active = Boolean(default=True, description="Active")
