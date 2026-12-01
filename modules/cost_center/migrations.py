# SPDX-License-Identifier: Apache-2.0
"""Cost-center (Dimensions) data migrations — hooks referenced by this module's ledger.

Each hook takes ``env``, is idempotent, and is a no-op where it does not apply, so it replays
safely once per database via the id clock.
"""
from fullfinity.engine.base import elevate, get_model

# The screens, actions, menus and access rules shipped under the old "analytic" names. Their
# identifiers changed with the rename to Dimensions, and an update does not remove a record
# whose identifier is no longer shipped — so without this a database kept a second set of
# menus, plus inherited views pointing at fields that no longer exist.
_OLD_RECORDS = {
    # Inheriting views first: a base view cannot go while a child still extends it.
    "UiView": [
        "financial_document_line_form_analytic", "journal_item_list_analytic",
        "analytic_tag_list_view", "analytic_tag_form_view", "analytic_dimension_tag_list_view",
        "analytic_dimension_list_view", "analytic_dimension_form_view",
        "analytic_distribution_list_view", "analytic_report_pivot_view",
        "analytic_report_chart_view", "analytic_report_list_view", "analytic_report_search_view",
    ],
    "UiMenu": ["cost_centers_menu", "analytic_dimensions_menu", "analytic_report_menu"],
    "WindowAction": ["analytic_tag_action", "analytic_dimension_action", "analytic_report_action"],
    "ModelAccess": [
        "analytic_dimension_admin_access", "analytic_dimension_user_access",
        "analytic_tag_admin_access", "analytic_tag_user_access", "analytic_distribution_access",
    ],
}


async def drop_the_analytic_screens(env):
    """Remove the records shipped under the old analytic identifiers; their renamed
    replacements are installed by the update itself."""
    with elevate():
        for model, identifiers in _OLD_RECORDS.items():
            Model = get_model(model)
            for identifier in identifiers:
                record = await Model.filter(identifier=identifier).first()
                if record is not None:
                    await record.delete()


async def drop_the_dimension_config_menus(env):
    """Dimensions and Dimension Values moved from menus to the Setup links on the Accounting
    settings tab. An update does not remove a menu whose identifier is no longer shipped, so
    without this a database kept both."""
    with elevate():
        Menu = get_model("UiMenu")
        for identifier in ("dimension_values_menu", "dimensions_menu"):
            record = await Menu.filter(identifier=identifier).first()
            if record is not None:
                await record.delete()
