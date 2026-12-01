# SPDX-License-Identifier: Apache-2.0
"""Every view's composed field list must be fetchable against its own model.

Composition collects more than the laid-out columns: the paths named by a widget's
`filter`, by a `visible`/`readonly` condition, by currencyField/avatarField and friends
all join the list, and that list goes straight into the record query as `with_fields`.
A path that doesn't resolve there is not a soft failure — the ORM refuses the whole
fetch, so one mis-rooted reference turns into a 500 on the entire screen (which is
exactly how an embedded view's line-level reference, leaking into its host's list
unrooted, first showed up).

This sweeps every view in the installed set, so a reference introduced anywhere —
including one an inheriting module patches in — is caught here rather than by a user
opening the record.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.action_builder import process_views, resolve_inheritance


# What the record endpoint appends to every view field list before it queries.
_ALWAYS_FETCHED = [
    "id",
    "identifier",
    "created_date",
    "updated_date",
    "created_by",
    "updated_by",
    "display_name",
]


class TestComposedViewFieldsAreFetchable(TestCase):
    async def test_every_view_field_list_is_fetchable(self):
        UiView = get_model("UiView")
        views = await UiView.filter(
            type__in=["Form", "List", "Kanban"], inherited_view__isnull=True
        ).all()
        self.assertTrue(views, "there should be views installed to check")

        for view in views:
            model = get_model(view.model)
            if model._transient:
                # No table to read — a transient model's form is built from defaults, never
                # from a record fetch.
                continue
            resolved = await resolve_inheritance(view)
            _arch, fields = await process_views(
                resolved.arch, view_model=view.model, view_type=view.type
            )
            if not fields:
                continue
            try:
                # Same shape the record endpoint issues: the view's fields plus the
                # housekeeping ones it always appends.
                await model.filter().with_fields(*fields, *_ALWAYS_FETCHED).first()
            except Exception as exc:
                # Stop at the first offender: a failed statement poisons the transaction, so
                # everything after it would report the same downstream noise instead of a
                # second real finding. The identifier here is what a fix starts from.
                raise AssertionError(
                    f"View '{view.identifier}' on {view.model} composes a field list its own "
                    f"record fetch rejects: {exc}"
                ) from exc
