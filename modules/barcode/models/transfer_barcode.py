# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TransferBarcode(Model):
    """Label-print automation on transfer validation.

    Lives in `barcode` (not `inventory`) because it reads `TransferType.print_on_done`
    — a field this module adds. Putting the access here keeps `inventory` free of any
    reference to a barcode-only field, so an inventory-only install never touches it.
    """

    __inherit__ = "Transfer"

    async def action_validate(self):
        result = await super().action_validate()
        # Auto-print lot/package labels when the transfer type opts in AND validation
        # actually completed (it may instead return a wizard, or raise).
        if self.state == "Done" and self.transfer_type and self.transfer_type.print_on_done:
            labels = await self._print_on_done_labels()
            if labels is not None:
                return labels
        return result

    async def _print_on_done_labels(self):
        """Return a report directive that prints labels for what this transfer just moved.

        Prefers lot/serial labels (the receipt-labeling case); falls back to package
        labels when the transfer packed goods but carries no tracked lots. Returns None
        (nothing labellable) so the caller keeps validation's own result. The `reload`
        flag refreshes the form after the print is generated.
        """
        await self.fetch_related("lines")
        lot_ids, package_ids = [], []
        for line in self.lines or []:
            if (line.done_qty) <= 0:
                continue
            await line.fetch_related("lot", "result_package")
            if line.lot and line.lot.id not in lot_ids:
                lot_ids.append(line.lot.id)
            if line.result_package and line.result_package.id not in package_ids:
                package_ids.append(line.result_package.id)

        ReportAction = get_model("ReportAction")
        if lot_ids:
            report = await ReportAction.filter(identifier="lot_label_print").first()
            model, instance_ids = "Lot", lot_ids
        elif package_ids:
            report = await ReportAction.filter(identifier="package_label_print").first()
            model, instance_ids = "Package", package_ids
        else:
            return None
        if not report:
            return None
        return {"type": "report", "report_id": report.id, "model": model, "instance_ids": instance_ids, "reload": True}
