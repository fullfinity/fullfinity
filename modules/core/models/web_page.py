# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WebPage(Model):
    _verbose_name = "Web Page"
    _track = True
    name = Char(
        max_length=255,
        description="Page Name",
        required=True,
    )
    slug = Char(
        max_length=255,
        description="Slug",
        hint="The page's address on the website. Unique per website.",
        default="",
    )
    # System pages (login, etc.) are managed by core and should not be deleted
    is_system = Boolean(
        description="System Page",
        default=False,
    )
    # A page's blocks are reached through `page_blocks` (the WebPageLayout rows), never a
    # ManyToMany. WebPageLayout is a model in its own right — it carries each block's
    # position and per-page settings, the website module extends it via __inherit__, and the
    # page builder addresses it directly over the data API. Naming it as a `through=` target
    # made the framework treat it as a link table, which meant its access rules were skipped
    # entirely: any internal user could rewrite any page's sections regardless of the
    # website grants. The M2M was also unused — every reader already goes via page_blocks.
    custom_js = JSON(
        description="Custom Scripts",
        hint="Addresses of extra JavaScript files this page loads.",
        required=False,
    )


class WebBlock(Model):
    _verbose_name = "Web Block"
    name = Char(
        max_length=255,
        description="Block Name",
        required=True,
    )
    identifier = Char(
        max_length=255,
        description="Identifier",
        hint="The block's stable, unique handle.",
        required=True,
    )
    content = Text(
        description="Content",
        hint="The block's HTML/Jinja2 template.",
        required=True,
    )
    inherited_block = ManyToOne(
        "WebBlock",
        related_name="extensions",
        description="Extends",
        hint="The block this one patches.",
        on_delete="SET NULL",
    )
    module = Char(
        max_length=255,
        description="Module",
        hint="The module that owns this block.",
    )
    default_settings = JSON(
        description="Default Settings",
        required=True,
    )

    async def create(cls, records):
        result = await super().create(records)
        for instance in result:
            await instance._validate_template_extension()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "content" in vals or "inherited_block" in vals:
            for record in records:
                await record._validate_template_extension()
        return result

    async def _validate_template_extension(self):
        """When this block extends another (web base-template inheritance), its patch directives
        must target a stable #id / [data-anchor] that exists in the base — the template analog of
        UiView._validate_view (R5/R6, see VIEW_INHERITANCE_STABILITY_SCOPE.md §2). Runs on
        create/update, exactly like view validation; the base is resolved via inherited_block.
        """
        from fullfinity.engine.template_compiler import validate_extension_directives

        await self.fetch_related("inherited_block")
        if not self.inherited_block:
            return  # a root/base block — nothing to target
        violations = validate_extension_directives(
            self.identifier, self.content or "", base_html=self.inherited_block.content or ""
        )
        if violations:
            raise UserError(
                t(
                    "WebBlock {identifier} inheritance errors against '{base}':\n  - {details}",
                    identifier=self.identifier,
                    base=self.inherited_block.identifier,
                    details="\n  - ".join(violations),
                )
            )


class WebPageLayout(Model):
    _verbose_name = "Web Page Layout"
    page = ManyToOne(
        "WebPage",
        related_name="page_blocks",
        on_delete="CASCADE",
        description="Page",
        hint="The page this block belongs to.",
    )
    block = ManyToOne(
        "WebBlock",
        related_name="block_pages",
        on_delete="CASCADE",
        description="Block",
        # A section is identified by the block it places — that is what a search names.
        searchable=True,
    )
    custom_settings = JSON(
        description="Settings",
        hint="This block's settings on this page.",
        required=False,
    )
    order = Integer(
        description="Order",
        hint="Position of the block on the page.",
        default=1,
        required=True,
    )
