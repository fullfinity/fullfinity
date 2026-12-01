# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TransferPutInPackWizard(Model):
    """
    Wizard behind "Put in Pack" on a transfer: takes what has been picked but not
    yet packed and puts it into one physical package.

    The package type is what makes a packed shipment rateable — its dimensions and
    tare weight are what the carrier quotes against — so it is asked for here rather
    than left to be filled in on the package afterwards, and is suggested from the
    packaging the goods were ordered in.
    """

    _transient = True
    _verbose_name = "Put in Pack"

    transfer = ManyToOne(
        "Transfer",
        related_name="put_in_pack_wizards",
        required=True,
        on_delete="CASCADE",
    )

    package_type = ManyToOne(
        "PackageType",
        related_name="put_in_pack_wizards",
        description="Package Type",
        on_delete="SET NULL",
        hint="Box or pallet this goes into. Its dimensions and empty weight are what the carrier rates.",
        filter="Q(active=True)",
    )
    package = ManyToOne(
        "Package",
        related_name="put_in_pack_wizards",
        description="Add to Package",
        on_delete="SET NULL",
        hint="Leave blank to open a new package.",
    )
    contents_summary = Text(
        description="Contents",
        readonly=True,
        hint="What has been picked and is not yet in a package.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Summarize the unpacked picked quantity and suggest a package type."""
        defaults = await super()._default_get(context)
        if not context:
            return defaults

        transfer_id = context.get("active_id") or context.get("default_transfer")
        if not transfer_id:
            return defaults

        transfer = await get_model("Transfer").filter(id=transfer_id).first()
        if not transfer:
            return defaults

        defaults["transfer"] = transfer_id
        lines = await transfer.unpacked_lines()

        summary = []
        for line in lines:
            await line.fetch_related("product_variant")
            name = line.product_variant.name if line.product_variant else "Product"
            summary.append(f"{line.done_qty:g} × {name}")
        defaults["contents_summary"] = "\n".join(summary)

        suggested = await transfer.suggested_package_type(lines)
        if suggested:
            defaults["package_type"] = suggested.id
        return defaults

    async def action_put_in_pack(self):
        """Open (or reuse) a package and move the picked-but-unpacked lines into it."""
        await self.fetch_related("transfer", "package", "package_type")
        if not self.transfer:
            raise UserError(t("No transfer selected."))

        lines = await self.transfer.unpacked_lines()
        if not lines:
            raise UserError(t("Nothing to pack — record what you've picked first."))

        package = self.package
        if package is None:
            await self.transfer.fetch_related("source_location", "company")
            package = await get_model("Package").create(
                package_type=self.package_type_id,
                location=self.transfer.source_location_id,
            )
        elif self.package_type_id and not package.package_type_id:
            await package.update(package_type=self.package_type_id)

        for line in lines:
            await line.update(result_package=package.id)

        return {
            "type": "close",
            "reload": True,
            "notify": t("Packed into {name}", name=package.name),
        }
