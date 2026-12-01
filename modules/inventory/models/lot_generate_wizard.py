# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class LotGenerateWizard(Model):
    """
    Wizard for generating lot/serial numbers on receipt lines.

    Lets the user pick which tracked products to generate names for
    and whether to overwrite existing lot_name text values.
    """

    _transient = True
    _verbose_name = "Generate Lot/Serial Numbers"

    transfer = ManyToOne(
        "Transfer",
        related_name="lot_generate_wizards",
        required=True,
        on_delete="CASCADE",
    )
    products = ManyToMany(
        "Product",
        related_name="lot_generate_wizards",
        through="FkLotgeneratewizardProduct",
        description="Products",
        hint="Select which products to generate lot/serial names for.",
    )
    overwrite = Boolean(
        default=False,
        description="Overwrite existing names",
        hint="Replace lot/serial numbers already typed on the lines. Lines linked to an existing Lot are never overwritten.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Pre-select all lot/serial tracked products from the transfer lines."""
        defaults = await super()._default_get(context)
        if not context:
            return defaults

        transfer_id = context.get("active_id") or context.get("default_transfer")
        if not transfer_id:
            return defaults

        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer_id).prefetch_related("lines").first()
        if not transfer:
            return defaults

        defaults["transfer"] = transfer_id

        # Pre-select every lot/serial-tracked product on the transfer. Return the
        # actual Product records (not bare ids) so serialize emits {id, display_name}
        # dicts — the shape the MultiCheckbox needs to render them pre-checked.
        products = []
        seen = set()
        for line in transfer.lines or []:
            await line.fetch_related("product_variant")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
            if product and product.tracking in ("Lot", "Serial") and product.id not in seen:
                products.append(product)
                seen.add(product.id)

        if products:
            defaults["products"] = products

        return defaults

    async def action_generate(self):
        """Generate lot/serial names for selected products."""
        if not self.transfer:
            raise UserError("No transfer linked.")

        await self.fetch_related("transfer", "products")
        transfer = self.transfer
        overwrite = self.overwrite or False
        selected_ids = {p.id for p in (self.products or [])}

        if not selected_ids:
            raise UserError("Select at least one product to generate names for.")

        await transfer.fetch_related("lines", "transfer_type")

        Sequence = get_model("Sequence")
        lot_names_by_product = {}
        generated_count = 0

        for line in transfer.lines or []:
            if line.lot:
                continue  # Already resolved to a Lot record — never overwrite

            if not overwrite and line.lot_name:
                continue  # Skip already-named lines unless overwriting

            await line.fetch_related("product_variant")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product

            if not product or product.tracking == "None":
                continue

            if product.id not in selected_ids:
                continue

            if product.tracking == "Serial":
                name = await Sequence.get_next("serial_number_sequence")
                await line.update(lot_name=name)
                generated_count += 1
            elif product.tracking == "Lot":
                if product.id not in lot_names_by_product:
                    lot_names_by_product[product.id] = await Sequence.get_next("lot_number_sequence")
                await line.update(lot_name=lot_names_by_product[product.id])
                generated_count += 1

        return {"type": "close", "reload": True}
