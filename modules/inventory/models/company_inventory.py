# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CompanyInventory(Model):
    """Extend Company to auto-create warehouse on company creation."""

    __inherit__ = "Company"

    async def create(cls, records):
        """Create company and auto-generate default warehouse."""
        result = await super().create(records)

        for company in result:
            # Check if inventory module is installed before creating warehouse
            Module = get_model("Module")
            inventory_module = await Module.filter(identifier="inventory", state="Installed").first()

            if inventory_module:
                Warehouse = get_model("Warehouse")
                # Let the code default derive from the name (e.g. "Acme Corp
                # Warehouse" -> "ACW"), so each company gets a distinct short
                # code instead of a shared generic one.
                await Warehouse.create(
                    name=f"{company.name} Warehouse",
                    company=company,
                )

        return result
