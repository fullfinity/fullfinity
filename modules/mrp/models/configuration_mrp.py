# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationMrp(Model):
    """MRP Configuration - extends base Configuration with manufacturing settings."""

    __inherit__ = "Configuration"

    mrp_use_work_orders = Boolean(
        default=False,
        description="Work Orders",
        hint="Enable multi-step manufacturing with work centers and operations.",
        groups=["mrp_manager_group"],
    )
    mrp_use_unbuild = Boolean(
        default=False,
        description="Unbuild Orders",
        hint="Allow disassembling finished products back into components.",
        groups=["mrp_manager_group"],
    )
    mrp_use_byproducts = Boolean(
        default=False,
        description="By-Products",
        hint="Allow defining secondary outputs on Bills of Materials.",
        groups=["mrp_manager_group"],
    )
    mrp_check_material_availability = Boolean(
        default=True,
        description="Block Production When Short",
        hint="Strict (default): block producing until every component is physically in "
        "stock. Turn off to defer to inventory rules — production proceeds, and a "
        "component only consumes below zero if that product allows negative stock "
        "(otherwise inventory still blocks the move).",
        groups=["mrp_manager_group"],
    )

    # A manufacturing order raised from demand is backward-scheduled from the date the
    # goods are needed, using the product's own manufacturing lead time. This is the
    # company-wide buffer subtracted on top, so production starts with some slack.
    manufacturing_start_buffer_days = Integer(
        default=0,
        description="Production Start Buffer (days)",
        hint="Start manufacturing orders this many days earlier than the demand date "
        "requires, on top of the product's own manufacturing lead time.",
        company_scoped=True, groups=["mrp_manager_group"],
    )

    # How far back OEE looks. A rolling window, because the number people act on is
    # "how is this machine running lately" — averaged over all time, a bad month two
    # years ago never washes out and a machine that has just been overhauled still
    # reads as broken.
    mrp_oee_window_days = Integer(
        default=30,
        description="OEE Window (days)",
        hint="How many days of history the availability, performance and quality "
             "figures on a work centre are measured over.",
        company_scoped=True, groups=["mrp_manager_group"],
    )

    # Install-on-toggle switches for the enterprise manufacturing add-ons. Declaring
    # installs_app is all that's needed — base Configuration mirrors install state on load
    # and installs/uninstalls on save (enabling while unlicensed raises LicenseError ->
    # UpgradeDialog from the install path). No override here.
    enable_capacity_planning = Boolean(
        installs_app="mrp_capacity",
        description="Capacity Planning",
        hint="Show the work-center load board and warn when planned orders would overload capacity.",
    )
    enable_engineering_changes = Boolean(
        installs_app="mrp_plm",
        description="Engineering Changes",
        hint="Version BOMs and route changes through Engineering Change Orders (ECO).",
    )
    enable_advanced_scheduling = Boolean(
        installs_app="mrp_aps",
        description="Advanced Scheduling",
        hint="Optimize and propose a leveled finite-capacity schedule (planner applies).",
    )
    enable_shop_floor = Boolean(
        installs_app="mrp_shopfloor",
        description="Shop Floor",
        hint="Show the fullscreen operator kiosk for driving work orders at a work center.",
    )
