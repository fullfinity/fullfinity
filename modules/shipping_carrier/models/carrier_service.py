# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CarrierService(Model):
    """A service level a carrier offers — "DHL Express Worldwide", "FedEx Ground".

    The carriers' own identifiers for these are opaque (`P`, `TPS`, `07`), and asking
    someone configuring a shipping method to type one from memory is not a
    configuration step anyone can complete. So each provider's `carrier_services()`
    is synced into records here and picked from a list, with the carrier's readable
    name on screen and its code kept where it belongs — on the record, for the API
    call.

    Synced (not authored): enabling an integration writes its catalog, and re-syncing
    updates names in place and archives what the carrier dropped, so a service a
    shipping method already points at never vanishes underneath it.
    """

    _verbose_name = "Carrier Service"
    _name_field = "name"

    name = Char(
        max_length=128,
        required=True,
        description="Service",
        hint="The carrier's name for this service level.",
    )
    # The carrier's own identifier — a routing key sent to their API, never displayed
    # as a choice, so it stays a Char rather than becoming user-facing text.
    code = Char(
        max_length=64,
        required=True,
        index=True,
        description="Service Code",
        hint="The identifier this service is known by in the carrier's API.",
    )
    integration = ManyToOne(
        "Integration",
        related_name="carrier_services_available",
        required=True,
        on_delete="CASCADE",
        description="Carrier",
    )
    active = Boolean(
        default=True,
        description="Active",
        hint="Archived when the carrier stops offering the service.",
    )

    _unique_together = [("integration", "code")]

    async def sync_for(cls, integration) -> int:
        """Write `integration.carrier_services()` into records. Returns the count.

        Idempotent — matches on (integration, code), so re-running after a provider
        update renames in place instead of duplicating.
        """
        services = await integration.carrier_services()
        existing = await cls.filter(integration=integration.id).include_archived().all()
        by_code = {record.code: record for record in existing}

        seen = set()
        for service in services:
            code = service.get("code") or ""
            name = service.get("name") or code
            if not code:
                continue
            seen.add(code)
            record = by_code.get(code)
            if record is None:
                await cls.create(name=name, code=code, integration=integration.id)
            elif record.name != name or not record.active:
                await record.update(name=name, active=True)

        # A service the carrier no longer offers is archived, never deleted — a
        # shipping method or a shipped delivery may still name it.
        for code, record in by_code.items():
            if code not in seen and record.active:
                await record.update(active=False)
        return len(seen)
