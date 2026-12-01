# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationRental(Model):
    """Rental settings on the shared Configuration form."""

    __inherit__ = "Configuration"

    # The current-liability account that holds customer security deposits until
    # they are refunded. Company-scoped — deposits post to each company's books.
    rental_deposit_account = ManyToOne(
        "Account",
        related_name="rental_deposit_config",
        description="Security Deposit Account",
        on_delete="SET NULL",
        company_scoped=True, groups=["rental_manager_group"],
        hint="Current-liability account that holds customer deposits until refunded.",
        # A deposit and a down payment are both customer money held as a current
        # liability, so blank resolves the same role rather than demanding setup. A
        # company that wants deposits kept separate pins a dedicated account here.
        default=lambda self: self._resolve_account_role("customer_down_payments"),
        filter="Q(type='Current Liability')",
    )
    # Default rental length (days) applied to a new rental's end date.
    rental_default_days = Integer(
        default=1,
        description="Default Rental Days",
        hint="Default number of days between rental start and end on a new order.",
        groups=["rental_manager_group"],
    )
    # Late fee as a percentage of the daily rate, per overdue day, used when the
    # product itself has no explicit Late Fee / Day set.
    rental_late_fee_percent = Float(
        default=100.0,
        description="Late Fee % of Daily Rate",
        hint="Overdue charge per day as a percentage of the daily rental rate, "
        "when the product has no explicit late fee.",
        groups=["rental_manager_group"],
    )
    # Toggle: allow confirming a rental that exceeds available stock for the window.
    rental_allow_overbooking = Boolean(
        default=False,
        description="Allow Overbooking",
        hint="Let agents confirm rentals even when not enough units are available for the window.",
        groups=["rental_manager_group"],
    )
    # Toggle: require the security deposit to be collected when the rental is
    # picked up (the bridge/pickup enforces it).
    rental_require_deposit = Boolean(
        default=False,
        description="Require Deposit on Pickup",
        hint="Block pickup until the security deposit has been collected.",
        groups=["rental_manager_group"],
    )
    # Toggle (rental_inventory bridge): draw rentals from real warehouse stock —
    # pickup ships the goods out of the warehouse and return receives them back,
    # and availability is read from on-hand instead of the units-for-rent count.
    # Off by default: a rental fleet is usually managed as its own pool (the
    # variant's "Units for Rent"), not received into sellable warehouse stock.
    rental_manage_warehouse_stock = Boolean(
        default=False,
        description="Manage Rental Stock in Warehouse",
        hint="Ship rented goods out of and back into warehouse stock, and base "
        "availability on on-hand. Requires the rental fleet to be received into stock.",
        groups=["rental_manager_group"],
    )
    # The days a rental that charges only working days pays for. Blank resolves to the
    # Monday-to-Friday week rental ships (data/), so the choice works on a fresh install; a
    # company with its own week — or its own holidays — names its schedule here.
    rental_work_schedule = ManyToOne(
        "WorkSchedule",
        related_name="rental_work_schedule_config",
        description="Working Schedule for Rentals",
        on_delete="SET NULL",
        company_scoped=True,
        groups=["rental_manager_group"],
        hint="The working days charged on a rental that charges only working days. Its "
        "holidays, and the company's, are not charged.",
        default=lambda self: self._resolve_rental_work_schedule(),
    )
    # Toggle: post the invoices the daily billing run raises for rentals billed by the
    # period, or leave them as drafts for someone to check.
    rental_post_period_invoices = Boolean(
        default=True,
        description="Post Period Invoices Automatically",
        hint="Post the invoices raised each billing period for rentals billed by the period. "
        "Off: they wait as drafts for you to check and post.",
        groups=["rental_manager_group"],
    )

    async def _resolve_rental_work_schedule(self):
        """The Monday-to-Friday week rental ships — by identifier, never the first schedule
        that happens to exist."""
        return await get_model("WorkSchedule").filter(identifier="rental_working_week").first()
