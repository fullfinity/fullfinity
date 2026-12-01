# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ReportTemplate(Model):
    _verbose_name = "Report Template"

    name = Char(max_length=255, required=True, description="Name", translate=True)
    content = Text(description="Template Content")
    template_type = Selection(
        choices=["Layout", "Report"],
        default="Report",
        description="Type",
        hint="Layout templates define header/footer structure. Report templates contain report content.",
    )
    inherited_template = ManyToOne(
        "ReportTemplate",
        related_name="extensions",
        description="Inherits From",
        hint="Parent template to extend. Leave empty for root layouts.",
        on_delete="SET NULL",
        # Only a Layout is extended — a report template holds content, not the
        # header/footer structure an extension contributes into.
        filter="Q(template_type='Layout')",
    )
    # A company-scoped customization (an overlay authored in Report Studio) sets `company` and
    # `inherited_template=<base>`; it applies ONLY when printing for that company. Shipped/base
    # templates and module extensions leave `company` empty (global). This is how a user's
    # report customization stays isolated to their company and never touches the shared base.
    company = ManyToOne(
        "Company",
        related_name="report_templates",
        on_delete="CASCADE",
        description="Company",
        hint="Set for a per-company customization; empty for shipped/global templates.",
    )
    module = Char(max_length=255, required=True, description="Module")
    # The Report Builder's structured customization list (the editor's own op format), stored so the
    # visual editor can faithfully reload and re-edit a saved overlay. `content` remains the compiled
    # inheritance directives the render engine consumes.
    builder_ops = JSON(description="Report Builder editor operations")

    async def create(cls, records):
        result = await super().create(records)
        for instance in result:
            await instance._validate_template_extension()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "content" in vals or "inherited_template" in vals:
            for record in records:
                await record._validate_template_extension()
        return result

    async def _validate_template_extension(self):
        """When this template extends another (report/PDF inheritance), its patch directives
        must target a stable #id / [data-anchor] that exists in the base — the template analog
        of UiView._validate_view (R5/R6, see VIEW_INHERITANCE_STABILITY_SCOPE.md §2). Runs on
        create/update, exactly like view validation; the base is resolved via inherited_template.
        """
        from fullfinity.engine.template_compiler import validate_extension_directives

        await self.fetch_related("inherited_template")
        if not self.inherited_template:
            return  # a root/base template — nothing to target
        violations = validate_extension_directives(
            self.name, self.content or "", base_html=self.inherited_template.content or ""
        )
        if violations:
            raise UserError(
                t(
                    "ReportTemplate {name} inheritance errors against '{base}':\n  - {details}",
                    name=self.name,
                    base=self.inherited_template.name,
                    details="\n  - ".join(violations),
                )
            )
