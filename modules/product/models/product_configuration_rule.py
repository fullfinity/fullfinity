# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductConfigurationRule(Model):
    """Which combinations of a product's attribute values can actually be built.

    Without these, every point in the cartesian product of a product's options is offered
    as orderable, so a customer can configure a bicycle with a frame that takes no such
    wheel, or a machine whose controller does not drive its motor. The rule says what the
    attribute lines cannot: that the options interact.

    A rule reads as **when → then**:

        when  every value in ``condition_values`` is chosen
        then  ``Forbids``  — none of ``target_values`` may be chosen
              ``Requires`` — at least one of ``target_values`` must be chosen

    Deliberately not a table of mutually-exclusive pairs. A pair can only ever say "not
    together", so the commonest real rule — *this frame requires one of these wheelsets* —
    has to be written as an exclusion against every wheelset that exists, and rewritten
    every time one is added. Condition-and-effect states it once, says it in the direction
    the person authoring it is thinking, and extends to conditions of more than one value
    ("carbon frame AND disc brakes forbid this hub") which pairs cannot express at all.

    An empty ``condition_values`` means the rule always applies — which makes ``Requires``
    with no condition the way to say "one of these must always be chosen".

    Rules are evaluated over the WHOLE selection, not just the part that defines a variant,
    so a rule may reference a Never-mode option (an engraving that a mini model cannot
    take). Variant generation, which only sees variant-defining values, skips the rules it
    cannot fully evaluate — see ``Product._configuration_rules_for_generation``.
    """

    _verbose_name = "Configuration Rule"
    _order_by = ["sequence ASC", "id ASC"]

    product = ManyToOne(
        "Product",
        related_name="configuration_rules",
        required=True,
        on_delete="CASCADE",
        description="Product",
    )
    sequence = Integer(default=10, description="Sequence")
    name = Char(
        max_length=255,
        description="Description",
        hint="What this rule expresses, in your own words — shown when it blocks a choice.",
    )
    condition_values = ManyToMany(
        "ProductAttributeValue",
        through="FkProductConfigRuleWhen",
        related_name="configuration_rule_conditions",
        description="When Selected",
        hint="The rule applies only when ALL of these are chosen. Leave empty to always apply.",
        filter="Q(product_lines__product=_parent.id)",
    )
    rule_type = Selection(
        choices=["Forbids", "Requires"],
        default="Forbids",
        max_length=20,
        required=True,
        description="Rule",
        hint="Forbids: none of the options below may be chosen.\nRequires: at least one must be.",
    )
    target_values = ManyToMany(
        "ProductAttributeValue",
        through="FkProductConfigRuleThen",
        related_name="configuration_rule_targets",
        description="Options",
        filter="Q(product_lines__product=_parent.id)",
    )

    async def get_display_name(self) -> str:
        for record in self:
            record.display_name = record.name or f"{record.rule_type}"

    # =========================================================================
    # LIFECYCLE — a rule change reshapes which variants should exist
    #
    # Variant generation filters by these rules, so writing one has to re-sync the product
    # the same way changing an attribute line does. Without this a rule would only govern
    # combinations created after it, leaving the ones it forbids sitting in the catalogue
    # as orderable — the failure being fixed, reintroduced through the back door.
    # =========================================================================

    async def create(cls, records):
        result = await super().create(records)
        await cls._resync(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        await cls._resync(records)
        return result

    async def delete(cls, records):
        products = await cls._products_of(records)
        result = await super().delete(records)
        await cls._resync_products(products)
        return result

    async def _products_of(cls, records):
        ids = set()
        for record in records:
            await record.fetch_related("product")
            if record.product is not None:
                ids.add(record.product.id)
        return ids

    async def _resync(cls, records):
        await cls._resync_products(await cls._products_of(records))

    async def _resync_products(cls, product_ids):
        Product = get_model("Product")
        for product_id in product_ids:
            product = await Product.filter(id=product_id).first()
            if product and product.has_variants:
                await product._sync_variants()

    # =========================================================================
    # EVALUATION
    #
    # The evaluator works on plain sets of attribute-value ids so it can be run many times
    # per keystroke (reachability asks it once per candidate option) without touching the
    # ORM. Loading is separate from deciding, on purpose.
    # =========================================================================

    async def load_for(cls, product):
        """Every rule of a product, reduced to the plain form the evaluator consumes."""
        rules = (
            await cls.filter(product=product)
            .prefetch_related("condition_values", "target_values")
            .order_by("sequence ASC", "id ASC")
            .all()
        )
        loaded = []
        for rule in rules:
            loaded.append(
                {
                    "name": rule.name or "",
                    "type": rule.rule_type,
                    "when": frozenset(v.id for v in (rule.condition_values or [])),
                    "then": frozenset(v.id for v in (rule.target_values or [])),
                }
            )
        return loaded

    def first_violation(cls, rules, chosen_ids):
        """The first rule a COMPLETE selection breaks, or None.

        Completeness matters for ``Requires``: a selection that has not yet reached the
        required attribute is not in breach, it is unfinished. Judging a partial selection
        would reject choices that are still perfectly good.
        """
        chosen = frozenset(chosen_ids)
        for rule in rules:
            if not rule["when"] <= chosen:
                continue
            if rule["type"] == "Forbids":
                if rule["then"] & chosen:
                    return rule
            elif rule["then"] and not (rule["then"] & chosen):
                return rule
        return None

    def breaks_a_prohibition(cls, rules, chosen_ids):
        """Whether a PARTIAL selection already breaks a ``Forbids`` rule.

        Both halves of Forbids only ever become more true as more is chosen, so a
        prohibition once broken can never be repaired — which makes this a sound way to
        abandon a branch early while searching. Requires has no such property and is
        deliberately not checked here.
        """
        chosen = frozenset(chosen_ids)
        for rule in rules:
            if rule["type"] != "Forbids":
                continue
            if rule["when"] <= chosen and (rule["then"] & chosen):
                return True
        return False

    def completion_exists(cls, rules, option_sets, fixed_ids):
        """Whether some way of finishing this selection satisfies every rule.

        ``option_sets`` is one list of candidate value ids per attribute still to answer;
        ``fixed_ids`` is what has been chosen already. Depth-first with the prohibition
        check above as the pruning test — the search spaces here are a handful of
        attributes wide, and pruning collapses the ones that are not.
        """
        fixed = frozenset(fixed_ids)
        if cls.breaks_a_prohibition(rules, fixed):
            return False
        if not option_sets:
            return cls.first_violation(rules, fixed) is None

        def search(index, chosen):
            if index == len(option_sets):
                return cls.first_violation(rules, chosen) is None
            for value_id in option_sets[index]:
                extended = chosen | {value_id}
                if cls.breaks_a_prohibition(rules, extended):
                    continue
                if search(index + 1, extended):
                    return True
            return False

        return search(0, fixed)
