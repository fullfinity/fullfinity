# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.context import name_search_ctx


async def _count_by_model_name(records, model_name, field_name):
    """Rows of `model_name` per model NAME, grouped in ONE query for the page.

    Views and record rules key on the model name string rather than a foreign key, so this
    cannot be an `aggregate=Count(...)` — that names a relation. Grouping by the name column
    gets the same one-query-per-page shape.

    A module-level function, NOT a method: inside a compute `self` is the whole recordset,
    and an underscore attribute read on a recordset is delegated to its FIRST record — so as
    a method this counted only row 0 of every multi-row page, and raised outright on an
    empty one.
    """
    records = [record for record in records]
    for record in records:
        setattr(record, field_name, 0)
    names = [record.model for record in records if record.model]
    if not names:
        return

    rows = (
        await get_model(model_name)
        .filter(model__in=names)
        .order_by()
        .annotate(hits=Count())
        .group_by("model")
        .all()
    )
    by_name = {row["model"]: row.get("hits") or 0 for row in rows}
    for record in records:
        setattr(record, field_name, by_name.get(record.model, 0))


class ModelRegistry(Model):
    _verbose_name = "Model"
    # Show the human-readable label (e.g. "Sales Order") wherever a model is picked/displayed,
    # not the technical class name ("SaleOrder"). `label` falls back to `name` for the handful
    # of internal models that ship no verbose_name, so it's never blank.
    _name_field = "label"
    name = Char(max_length=255, description="name", required=True, searchable=True)
    model = Char(max_length=255, required=True)
    module = Char(max_length=255, required=True)
    table_name = Char(max_length=255)
    verbose_name = Char(max_length=255, description="Verbose Name", searchable=True)
    name_field = Char(max_length=255, default="name", description="Name Field")
    is_through_table = Boolean(default=False, description="Is Through Table")
    is_transient = Boolean(default=False, description="Is Transient Model")
    collaborate = Boolean(default=False, description="Has Collaboration (messages, attachments, activities)")
    track = Boolean(default=False, description="Has Change Tracking (audit trail)")
    unique_together = Text(description="Unique Together Constraints (JSON)")
    # STORED so it resolves as the record's display name in a List row / breadcrumb / relation
    # reference. `_name_field` is `label`; a non-stored computed name field can't be hydrated by
    # the list fast-path and falls back to the id ("model has no name field"). Stored + its own
    # `_calc_label` recompute (on verbose_name/name change) keeps it correct and never blank.
    label = Char(max_length=255, calculate="_calc_label", store=True, description="Model")

    # Fields, access rights, actions and cron jobs point back here with a real relation and are
    # embedded on the developer Model form directly. Views and record rules key on the model
    # NAME string (no FK to ModelRegistry), so they can't be an embedded O2M — they're reached
    # from the form's header rail via these live counts + link-button actions instead.
    view_count = Integer(calculate="_calc_view_count", store=False, description="Views")
    record_rule_count = Integer(calculate="_calc_record_rule_count", store=False, description="Record Rules")

    @Model.calculate("verbose_name", "name")
    async def _calc_label(self):
        for record in self:
            record.label = record.verbose_name or record.name

    @Model.calculate()
    async def _calc_view_count(self):
        await _count_by_model_name(self, "UiView", "view_count")

    @Model.calculate()
    async def _calc_record_rule_count(self):
        await _count_by_model_name(self, "RecordRule", "record_rule_count")

    async def action_view_ui_views(self):
        """Open this model's views (the 'Views' link-button on the developer Model form)."""
        from fullfinity.engine.action_builder import get_action

        return await get_action(identifier="dev_views_action", global_filter=f"Q(model='{self.model}')")

    async def action_view_record_rules(self):
        """Open this model's record rules (the 'Record Rules' link-button on the Model form)."""
        from fullfinity.engine.action_builder import get_action

        return await get_action(identifier="dev_record_rules_action", global_filter=f"Q(model='{self.model}')")

    async def name_search(cls, term=None, limit=None, filters=None, operator="icontains"):
        # A "pick a model" dropdown (automation target, cron model, report action,
        # saved filter, access right…) means a real, persisted model. Through tables
        # are internal join tables — never user-pickable in ANY combo — so they're
        # always excluded. Transient models (wizards/overviews) have no stored records,
        # so they're excluded by default too; a picker that legitimately targets one
        # opts back in with ctx {include_transient: true} on the field.
        filter_q = Q(is_through_table=False)
        if not name_search_ctx.get().get("include_transient"):
            filter_q = filter_q & Q(is_transient=False)
        filters = (filters & filter_q) if filters is not None else filter_q

        # An exact lookup (an imported value) accepts the readable name or the class name. A
        # typed search goes through the declared search set — label, verbose_name and name.
        if term and operator == "eq":
            return await super().name_search(limit=limit, filters=filters & (Q(verbose_name=term) | Q(name=term)))
        return await super().name_search(term=term, limit=limit, filters=filters, operator=operator)
