# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class StorageRule(Model):
    """
    Storage rules (putaway rules) determine where incoming products should be stored.
    When goods arrive at a trigger location, matching rules suggest
    or automatically assign the destination storage location.

    This is a putaway rule (storage strategy per product/category/location).
    """

    _verbose_name = "Storage Rule"
    _order_by = ["sequence ASC", "id ASC"]

    name = Char(
        max_length=255,
        description="Rule Name",
        required=True,
    )
    active = Boolean(default=True, description="Active")
    sequence = Integer(
        default=10,
        description="Priority",
        hint="Lower numbers are evaluated first. First matching rule wins.",
    )

    # Trigger: where goods arrive
    trigger_location = ManyToOne(
        "Location",
        related_name="storage_rules_triggered",
        description="Trigger Location",
        required=True,
        on_delete="CASCADE",
        hint="Location where goods arrive (e.g., Input, Receiving Dock).",
        filter="Q(location_type='Storage')",
    )

    # Destination: where goods should be stored
    storage_location = ManyToOne(
        "Location",
        related_name="storage_rules_destination",
        description="Storage Location",
        required=True,
        on_delete="CASCADE",
        hint="Location where matching products should be stored.",
        filter="Q(location_type='Storage')",
    )

    # Matching criteria (all optional - if none set, matches everything)
    product = ManyToOne(
        "Product",
        related_name="storage_rules",
        description="Product",
        on_delete="CASCADE",
        hint="If set, rule only applies to this specific product (all variants).",
    )
    product_category = ManyToOne(
        "ProductCategory",
        related_name="storage_rules",
        description="Product Category",
        on_delete="CASCADE",
        hint="If set, rule applies to all products in this category.",
    )

    # Storage method
    storage_method = Selection(
        choices=["Fixed", "Closest", "Empty"],
        default="Fixed",
        max_length=20,
        description="Storage Method",
        hint=(
            "Fixed: Always use storage location.\n"
            "Closest: Find nearest available.\n"
            "Empty: Find empty child location."
        ),
    )

    # Capacity check
    check_capacity = Boolean(
        default=False,
        description="Check Capacity",
        hint="If enabled, skip this rule if storage location is at capacity.",
    )

    # Company scope
    company = ManyToOne(
        "Company",
        related_name="storage_rules",
        description="Company",
        on_delete="CASCADE",
    )

    async def matches(self, product=None, product_category=None):
        """
        Check if this rule matches the given product/category.

        Args:
            product: Product template to match
            product_category: Optional category to match

        Returns:
            True if the rule should apply
        """
        if not self.active:
            return False

        await self.fetch_related("product", "product_category")

        # If rule has specific product, must match exactly
        if self.product:
            if not product or product.id != self.product.id:
                return False

        # If rule has category, product must be in that category (or child category)
        if self.product_category:
            if not product:
                return False
            await product.fetch_related("category")
            if not product.category:
                return False

            # Check direct match or parent category match
            matched = await self._check_category_match(product.category, self.product_category)
            if not matched:
                return False

        return True

    async def _check_category_match(self, category, target_category):
        """
        Check if category matches target or is a child of target.

        Uses cycle detection to prevent infinite loops if category
        hierarchy has circular references.

        Args:
            category: ProductCategory to check
            target_category_id: Target category ID

        Returns:
            True if category matches or is descendant of target
        """
        if category.id == target_category.id:
            return True

        # Check parent hierarchy with cycle detection
        visited = {category.id}
        current = category

        while current.parent:
            await current.fetch_related("parent")
            current = current.parent

            # Prevent infinite loop from circular hierarchy
            if current.id in visited:
                break
            visited.add(current.id)

            if current.id == target_category.id:
                return True

        return False

    async def get_storage_location(self, product=None, product_variant=None, quantity=None):
        """
        Get the actual storage location based on storage method.

        Args:
            product: Product template
            product_variant: Specific variant (for future variant-specific storage)
            quantity: Quantity being stored (for capacity checks)

        Returns:
            Location to use, or None if not available
        """
        await self.fetch_related("storage_location")

        if self.storage_method == "Fixed":
            # Always return the configured storage location
            if self.check_capacity:
                is_available = await self._check_location_capacity(self.storage_location, quantity)
                if not is_available:
                    return None
            return self.storage_location

        elif self.storage_method == "Empty":
            # Find an empty child location
            Location = get_model("Location")
            child_locations = (
                await Location.filter(
                    parent=self.storage_location,
                    location_type="Storage",
                )
                .order_by("posx ASC", "posy ASC", "posz ASC")
                .all()
            )

            for loc in child_locations:
                # Check if location has any stock levels
                StockLevel = get_model("StockLevel")
                stock_level_count = await StockLevel.filter(location=loc).count()
                if stock_level_count == 0:
                    return loc

            # No empty location found, fall back to parent
            return self.storage_location

        elif self.storage_method == "Closest":
            # Find nearest available location using bin coordinates
            Location = get_model("Location")
            child_locations = await Location.filter(
                parent=self.storage_location,
                location_type="Storage",
            ).all()

            if not child_locations:
                return self.storage_location

            # Sort by distance from origin (0,0,0)
            # In real warehouse, would use current picker location
            def distance(loc):
                return (loc.posx ** 2 + loc.posy ** 2 + loc.posz ** 2) ** 0.5

            sorted_locs = sorted(child_locations, key=distance)

            for loc in sorted_locs:
                if self.check_capacity:
                    is_available = await self._check_location_capacity(loc, quantity)
                    if is_available:
                        return loc
                else:
                    return loc

            # Fall back to parent
            return self.storage_location

        return self.storage_location

    async def _check_location_capacity(self, location, quantity):
        """
        Check if location has capacity for the given quantity.

        Args:
            location: Location to check
            quantity: Quantity to store

        Returns:
            True if location has capacity
        """
        await location.fetch_related("capacity_qty")
        capacity = location.capacity_qty
        if capacity <= 0:
            return True

        StockLevel = get_model("StockLevel")
        current_qty = await StockLevel.filter(location=location).sum("quantity") or 0
        incoming = quantity or 0
        return (current_qty + incoming) <= capacity

    async def find_storage_location(cls, trigger_location, product, product_variant=None, quantity=None):
        """
        Find the best storage location for a product arriving at trigger_location.
        Evaluates rules in sequence order and returns first match.

        Args:
            trigger_location: Location where goods are arriving
            product: Product template being stored
            product_variant: Specific variant (optional)
            quantity: Quantity being stored (optional, for capacity checks)

        Returns:
            Location to store the product, or None if no rule matches
        """
        if not trigger_location:
            return None

        rules = (
            await cls.filter(
                trigger_location=trigger_location,
                active=True,
            )
            .order_by("sequence ASC")
            .all()
        )

        for rule in rules:
            if await rule.matches(product=product):
                loc = await rule.get_storage_location(
                    product=product,
                    product_variant=product_variant,
                    quantity=quantity,
                )
                if loc:
                    return loc

        return None
