# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmailBlock(Model):
    """A drag-and-drop email block definition — the email analogue of a website section
    template. Same schema-driven mechanism (a Jinja `template` + a `schema` of editable
    fields + `default_settings`), retargeted to the email medium: templates are
    table-based with inline styles (see the render pipeline in ``_render.py``).

    Seeded from ``templates/email_blocks.yaml``; the importer inlines each referenced
    ``.jinja`` file into ``template``. Bridges may contribute their own blocks (e.g. a
    Product block in ``campaign_crm``) — each with a globally unique ``identifier``.
    """

    _verbose_name = "Email Block"
    _order_by = ["category ASC", "sequence ASC", "name ASC"]
    # A block we redesign reaches every database where nobody edited it (shipped_revisions.json).
    _shipped_text_fields = ("name", "template", "schema", "default_settings")

    identifier = Char(max_length=255, required=True, index=True, unique=True, description="Identifier")
    name = Char(max_length=255, required=True, description="Name", translate=True)
    category = Selection(
        choices=[
            "Header",
            "Hero",
            "Content",
            "Media",
            "Call to Action",
            "Footer",
        ],
        description="Category",
    )
    template = Text(required=True, description="Template")
    schema = JSON(description="Editable Fields")
    default_settings = JSON(description="Default Settings")
    icon = Char(max_length=100, description="Icon")
    sequence = Integer(default=10, description="Sequence")
    active = Boolean(default=True, description="Active")

    async def palette(cls):
        """The active block palette for the email builder — the definitions the property panel
        and add-block picker are generated from."""
        blocks = await cls.filter(active=True).order_by("category ASC", "sequence ASC", "name ASC").all()
        return [
            {
                "identifier": b.identifier,
                "name": b.name,
                "category": b.category,
                "icon": b.icon,
                "schema": b.schema or [],
                "default_settings": b.default_settings or {},
            }
            for b in blocks
        ]

    @Model.client_callable
    async def render_preview(self):
        """Render this block with its default settings into a clean 600px email frame — the
        live thumbnail the add-block picker shows (the email analogue of the website builder's
        section-template preview cards). Brand tokens resolved + CSS inlined, no footer."""
        import types
        from ._render import render_body, resolve_vars, inline_css, DEFAULT_BRAND

        templates = {self.identifier: (self.template, self.default_settings or {})}
        sample = types.SimpleNamespace(name="Sample Name", first_name="Sample", email="sample@example.com")
        context = {"record": sample, "contact": sample, "campaign": None}
        body = render_body(
            [{"template_identifier": self.identifier, "settings_data": self.default_settings or {}}],
            templates, context, preview=False,
        )
        doc = (
            '<!DOCTYPE html><html><head><meta charset="utf-8"/>'
            '<style>body{margin:0;padding:0;background:var(--brand-surface);'
            'font-family:var(--brand-font);}</style></head>'
            '<body><table role="presentation" width="600" cellpadding="0" cellspacing="0" '
            'style="width:600px;background:var(--brand-surface);">'
            f"{body}</table></body></html>"
        )
        return {"html": inline_css(resolve_vars(doc, dict(DEFAULT_BRAND)))}
