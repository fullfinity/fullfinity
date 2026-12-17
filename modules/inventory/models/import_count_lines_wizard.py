# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
import csv
import io
import base64


class ImportCountLinesWizard(Model):
    """
    Wizard for importing/exporting inventory count lines.

    Workflow:
    1. User opens wizard from inventory count form
    2. Downloads CSV template with current lines (ID, Product, Lot, etc., Counted Qty to fill)
    3. Fills in counted quantities in the CSV
    4. Uploads the CSV back
    5. System updates the lines with the counted quantities
    """

    _transient = True
    _verbose_name = "Import Count Lines"

    inventory_count = ManyToOne(
        "InventoryCount",
        related_name="import_wizards",
        required=True,
        on_delete="CASCADE",
    )

    upload_file = File(
        description="Upload File",
        hint="Upload a CSV file with counted quantities",
    )

    # Info fields (readonly)
    line_count = Integer(
        default=0,
        calculate="compute_line_count",
        store=False,
        description="Lines to Update",
    )

    @Model.calculate()
    async def compute_line_count(self):
        """Count lines in the inventory count."""
        for record in self:
            if record.inventory_count:
                await record.fetch_related("inventory_count")
                InventoryCountLine = get_model("InventoryCountLine")
                record.line_count = await InventoryCountLine.filter(inventory_count=record.inventory_count).count()
            else:
                record.line_count = 0

    async def action_download_template(self):
        """
        Generate and download a CSV template with current lines.
        The CSV includes line ID for matching on import.
        """
        await self.fetch_related("inventory_count", "inventory_count__lines")

        if not self.inventory_count:
            raise UserError("No inventory count selected.")

        InventoryCountLine = get_model("InventoryCountLine")
        lines = (
            await InventoryCountLine.filter(inventory_count=self.inventory_count)
            .prefetch_related(
                "location",
                "product_variant",
                "product_variant__product",
                "lot",
                "owner",
                "package",
            )
            .all()
        )

        if not lines:
            raise UserError("No lines to export. Start the count first to populate lines.")

        # Create CSV in memory
        output = io.StringIO()
        writer = csv.writer(output)

        # Header row
        writer.writerow(
            [
                "Identifier",
                "Bin",
                "Product",
                "Variant",
                "Lot/Serial",
                "Owner",
                "Package",
                "Expected Qty",
                "Counted Qty",  # This is what users fill in
            ]
        )

        # A blind count's sheet leaves the expected column empty: the counter is to write down
        # what they find, not check it against the system's figure.
        blind = self.inventory_count.count_type == "Cycle"

        # Data rows
        for line in lines:
            product_name = ""
            variant_name = ""
            if line.product_variant:
                variant_name = line.product_variant.name or ""
                if line.product_variant.product:
                    product_name = line.product_variant.product.name or ""

            lot_name = line.lot.name if line.lot else ""
            owner_name = line.owner.name if line.owner else ""
            package_name = line.package.name if line.package else ""

            writer.writerow(
                [
                    line.identifier,
                    line.location.complete_name if line.location else "",
                    product_name,
                    variant_name,
                    lot_name,
                    owner_name,
                    package_name,
                    "" if blind else line.expected_qty,
                    line.counted_qty,  # Pre-fill with current value (0 or existing)
                ]
            )

        csv_content = output.getvalue()
        output.close()

        # Encode as base64 for download
        csv_bytes = csv_content.encode("utf-8")
        csv_base64 = base64.b64encode(csv_bytes).decode("utf-8")

        # Generate filename
        count_name = self.inventory_count.name or f"count_{self.inventory_count.id}"
        filename = f"{count_name}_lines.csv"

        return {
            "type": "file_download",
            "filename": filename,
            "content": csv_base64,
            "mimetype": "text/csv",
        }

    async def action_confirm(self):
        """
        Process the uploaded CSV and update line quantities.
        """
        await self.fetch_related("inventory_count")

        if not self.inventory_count:
            raise UserError("No inventory count selected.")

        # Check state - only allow import in Draft or In Progress
        if self.inventory_count.state not in ["Draft", "In Progress"]:
            raise UserError("Can only import counts for Draft or In Progress counts.")

        # Parse the file data (format: filename;content_type;base64,data)
        file_value = self.upload_file
        if not file_value or not isinstance(file_value, str):
            raise UserError("Please upload a CSV file first.")

        try:
            parts = file_value.split(";")
            if len(parts) != 3 or "," not in parts[2]:
                raise UserError("Invalid file format.")
            filename, content_type, base64_part = parts
            base64_data = base64_part.split(",")[1]
            csv_content = base64.b64decode(base64_data).decode("utf-8")
        except Exception as e:
            raise UserError(t("Failed to read uploaded file: {error}", error=str(e)))

        # Parse CSV
        try:
            reader = csv.DictReader(io.StringIO(csv_content))
            rows = list(reader)
        except Exception as e:
            raise UserError(t("Failed to parse CSV: {error}", error=str(e)))

        if not rows:
            raise UserError("CSV file is empty or has no data rows.")

        # Validate required columns
        required_cols = ["Identifier", "Counted Qty"]
        first_row_keys = rows[0].keys() if rows else []
        missing_cols = [col for col in required_cols if col not in first_row_keys]
        if missing_cols:
            raise UserError(t("Missing required columns: {columns}", columns=", ".join(missing_cols)))

        # Process rows
        InventoryCountLine = get_model("InventoryCountLine")
        updated_count = 0
        errors = []

        for row_num, row in enumerate(rows, start=2):  # Start at 2 (header is row 1)
            identifier = row.get("Identifier", "").strip()
            counted_qty_str = row.get("Counted Qty", "").strip()

            if not identifier:
                continue  # Skip empty rows

            try:
                counted_qty = float(counted_qty_str) if counted_qty_str else 0.0
            except ValueError:
                errors.append(t("Row {row}: Invalid Counted Qty '{qty}'", row=row_num, qty=counted_qty_str))
                continue

            # Find and update the line by identifier
            line = await InventoryCountLine.filter(identifier=identifier, inventory_count=self.inventory_count).first()

            if not line:
                errors.append(
                    t("Row {row}: Line '{identifier}' not found in this count", row=row_num, identifier=identifier)
                )
                continue

            # A row handed back as the template gave it was not counted — the template
            # pre-fills each line's current figure. Writing it would mark the line counted
            # NOW and compare that old figure with today's stock, posting every move made
            # since the count started; left alone, the line is settled at validation.
            if counted_qty == line.counted_qty:
                continue

            # Update the counted quantity
            await line.update(counted_qty=counted_qty)
            updated_count += 1

        # Build result message
        message = t_plural("Updated {count} line.", "Updated {count} lines.", count=updated_count)
        if errors:
            message += " " + t("Errors: {errors}", errors="; ".join(errors[:5]))
            if len(errors) > 5:
                message += " " + t("... and {count} more errors.", count=len(errors) - 5)

        return {
            "type": "close",
            "reload": True,
            "notify": message,
        }
