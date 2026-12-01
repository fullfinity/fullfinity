# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TransferGroup(Model):
    """
    Transfer group for merging related transfers together.
    """

    _verbose_name = "Transfer Group"
    _order_by = ["created_date DESC", "id DESC"]

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    key = Char(
        max_length=255,
        description="Grouping Key",
        index=True,
        hint="Used to merge related transfer demands.",
    )
    route = ManyToOne(
        "Route",
        related_name="transfer_groups",
        description="Route",
        on_delete="SET NULL",
    )
    route_step = ManyToOne(
        "RouteStep",
        related_name="transfer_groups",
        description="Route Step",
        on_delete="SET NULL",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="transfer_groups",
        description="Warehouse",
        on_delete="SET NULL",
    )
    source_location = ManyToOne(
        "Location",
        related_name="transfer_groups_source",
        description="Source Location",
        on_delete="SET NULL",
        filter="Q(location_type__neq='Group')",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="transfer_groups_dest",
        description="Destination Location",
        on_delete="SET NULL",
        filter="Q(location_type__neq='Group')",
    )
    scheduled_date = Datetime(description="Scheduled Date")
    contact = ManyToOne(
        "Contact",
        related_name="transfer_groups",
        description="Contact",
        on_delete="SET NULL",
    )
    origin_reference = Char(
        max_length=255,
        description="Origin Reference",
    )
    company = ManyToOne(
        "Company",
        related_name="transfer_groups",
        description="Company",
        on_delete="CASCADE",
        related_field="warehouse__company",
    )

    @Model.calculate("id")
    async def compute_name(self):
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"TG-{str(record.id).zfill(5)}"

    def build_key(
        cls,
        route=None,
        route_step=None,
        warehouse=None,
        source_location=None,
        dest_location=None,
        scheduled_date=None,
        contact=None,
    ):
        date_value = ""
        if scheduled_date:
            date_value = scheduled_date if isinstance(scheduled_date, str) else scheduled_date.isoformat()
        return "|".join(
            [
                str(route.id) if route else "0",
                str(route_step.id) if route_step else "0",
                str(warehouse.id) if warehouse else "0",
                str(source_location.id) if source_location else "0",
                str(dest_location.id) if dest_location else "0",
                date_value,
                str(contact.id) if contact else "0",
            ]
        )

    async def get_or_create_group(
        cls,
        route=None,
        route_step=None,
        warehouse=None,
        source_location=None,
        dest_location=None,
        scheduled_date=None,
        contact=None,
        origin_reference=None,
        company=None,
    ):
        """Get existing or create new transfer group.

        The route_step's `group_propagation` field controls merging behavior:
          Propagate: standard grouping by (route, step, locations, date, contact)
          Fixed:     all transfers from this step share one group (key omits date/contact)
          None:      never merge — always create a fresh group with a unique key
        """
        propagation = "Propagate"
        if route_step is not None:
            propagation = route_step.group_propagation or "Propagate"

        if propagation == "None":
            # Each call gets a unique group — bypass merge lookup entirely
            import uuid

            key = f"none|{uuid.uuid4().hex}"
            return await cls.create(
                key=key,
                route=route,
                route_step=route_step,
                warehouse=warehouse,
                source_location=source_location,
                dest_location=dest_location,
                scheduled_date=scheduled_date,
                contact=contact,
                origin_reference=origin_reference,
                company=company,
            )

        if propagation == "Fixed":
            # Merge ALL transfers from this step into one group, ignoring date/contact
            key = "fixed|" + "|".join(
                [
                    str(route.id) if route else "0",
                    str(route_step.id) if route_step else "0",
                    str(warehouse.id) if warehouse else "0",
                    str(source_location.id) if source_location else "0",
                    str(dest_location.id) if dest_location else "0",
                ]
            )
        else:
            key = cls.build_key(
                route=route,
                route_step=route_step,
                warehouse=warehouse,
                source_location=source_location,
                dest_location=dest_location,
                scheduled_date=scheduled_date,
                contact=contact,
            )

        group = await cls.filter(key=key).first()
        if group:
            return group

        return await cls.create(
            key=key,
            route=route,
            route_step=route_step,
            warehouse=warehouse,
            source_location=source_location,
            dest_location=dest_location,
            scheduled_date=scheduled_date,
            contact=contact,
            origin_reference=origin_reference,
            company=company,
        )
