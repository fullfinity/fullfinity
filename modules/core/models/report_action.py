# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ReportAction(Model):
    _verbose_name = "Report Action"
    name = Char(max_length=255, required=True, translate=True)
    template = ManyToOne("ReportTemplate", related_name="actions", on_delete="SET NULL")
    # Optional: a record-bound report names its model (the report body reads that model's
    # fields). A model-less report (a wizard/aggregate report driven by report_data) leaves it
    # empty — reference validation then skips bare-name field checks (no schema to resolve
    # against). See docs/.../architecture/upgrade-transparency.md (report render conventions).
    model = ManyToOne("ModelRegistry", related_name="templates", on_delete="CASCADE")
    paper_format = ManyToOne("PaperFormat", related_name="templates", on_delete="SET NULL")
    orientation = Selection(
        choices=["Portrait", "Landscape"],
        description="Page Orientation",
        hint="Optional orientation override. If not set, uses paper format default.",
    )
    layout_template = ManyToOne(
        "ReportTemplate",
        related_name="layout_actions",
        on_delete="SET NULL",
        description="Layout Template",
        hint="Optional layout override. If not set, uses company default.",
    )
    report_type = Selection(choices=["PDF", "HTML"], default="PDF")
    store_copy = Boolean(
        default=False,
        description="Store a Copy",
        hint="Keep an immutable copy of the generated document on the record. Once stored, "
        "reprinting returns the same file. For single-record reports only. The owning "
        "module must invalidate the copy (invalidate_stored_report) when the record changes.",
    )
    draft_watermark = Boolean(
        default=False,
        description="Draft Watermark",
        hint="Show a 'DRAFT' watermark across the page when the record's state is Draft. "
        "A model may instead expose a 'report_watermark' field for custom watermark text.",
    )
    data_method = Char(
        max_length=255,
        description="Data Method",
        hint="Optional method name on the report's model returning a dict of extra "
        "template data for each record (e.g. computed totals). Its keys are merged "
        "on top of the record's serialized fields. For record-based reports only.",
    )
    visible = Text(
        description="Visible When",
        hint="Optional Q-expression naming which records this report applies to "
        "(e.g. \"Q(transfer_type__direction='Outbound')\"). A form's print menu hides the "
        "report for a record that fails it, and a bulk print from a list renders only the "
        "records that pass. Leave empty to offer the report for every record.",
    )
    filename_pattern = Char(
        max_length=255,
        description="Filename Pattern",
        hint="Jinja template for the download filename, evaluated against the record "
        "(e.g. 'Sale Order {{ name }}'). The extension is added automatically. "
        "Falls back to the report name when empty or when printing multiple records.",
    )
    module = Char(max_length=255, required=True)

    def _check_visible_conditions(cls, records):
        """Refuse a `visible` condition that is not a parsable Q-expression.

        Loud HERE, where the module author can fix it, is what lets the two runtime callers
        (the print menu, the print endpoint) treat an unparsable condition as "offer the
        report" — a document silently withheld by a typo is the worse failure of the two.
        """
        from fullfinity.engine.fields import field_label
        from fullfinity.engine.q_expression_utils import QParseError
        from fullfinity.engine.report_visibility import condition_of, parse_visible_condition

        label = field_label("ReportAction", "visible")

        for record in records:
            condition = condition_of(record)
            if not condition:
                continue
            try:
                parse_visible_condition(condition)
            except QParseError as exc:
                raise ValidationError(  # i18n: diagnostic — authoring output, quoting the parser
                    f"{record.name}: {label} must be a Q-expression — {exc}"
                ) from exc

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save, check_report_body_on_save

        await check_references_on_save(result)      # filename_pattern (Jinja over the model)
        await check_report_body_on_save(result)     # the report template body
        cls._check_visible_conditions(result)       # the `visible` record condition

        # Carried in the composed action payload (`reports`), which the browser caches by the
        # UI-metadata version.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save, check_report_body_on_save

        await check_references_on_save(records, only_fields=set(vals))
        await check_report_body_on_save(records)
        if "visible" in vals:
            cls._check_visible_conditions(records)

        # Carried in the composed action payload (`reports`), which the browser caches by the
        # UI-metadata version.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result


class PaperFormat(Model):
    _verbose_name = "Paper Format"
    name = Char(max_length=255, required=True)
    paper_size = Char(max_length=50, default="A4")  # Example values: 'A4', 'Letter', etc.
    orientation = Selection(choices=["Portrait", "Landscape"], default="Portrait", description="Page Orientation")
    margin_top = Float(default=20.0)  # Margin in millimeters
    margin_bottom = Float(default=20.0)
    margin_left = Float(default=20.0)
    margin_right = Float(default=20.0)
    header_spacing = Float(default=10.0)  # Space between header and content
    footer_spacing = Float(default=10.0)  # Space between content and footer
    footer_height = Float(default=12.0)  # Height of the footer in millimeters
