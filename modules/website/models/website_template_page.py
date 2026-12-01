# SPDX-License-Identifier: Apache-2.0
"""Route-backed template pages: the pages an app renders, laid out by the site's owner.

A shop listing, a cart, a blog index — an app owns *what these pages show* (the catalog, the
basket, the latest posts) but not *what surrounds it*. Hardcode the whole page in a template
and the owner cannot put a hero above the post list or a newsletter block under the catalog,
which is the first thing anyone asks for. Give them an ordinary CMS page and the app has
nowhere to put the live content.

So: a real ``WebPage`` whose body is sections, one of which is **locked** — the dynamic core
the route feeds (the product grid, the post list). Everything else on the page is the
owner's to add, reorder and delete.

This registry is what makes that mechanism available to every app instead of one. A module
seeds a row saying "page type ``blog``, served at ``/blog``, core section ``blog_post_list``,
these companions to start with" and gets an editable page, a builder that can open it, and a
preview whose links reach it. The mechanism was written for the storefront and lived inside
ecommerce; the blog needed exactly it, which is the point at which a copy becomes a registry.

The ``route`` is also the INVERSE the page builder needs: a visitor's click on ``/blog`` in
the preview has to find the record behind it, and only this row knows that ``/blog`` and the
sentinel slug ``__blog__`` are the same page.
"""

from fullfinity.engine.base import *


class WebsiteTemplatePage(Model):
    _verbose_name = "Template Page"
    _order_by = ["sequence ASC", "name ASC"]

    active = Boolean(default=True, description="Active")

    name = Char(
        max_length=100,
        required=True,
        description="Name",
        hint="What the page is called in the builder and the page list ('Shop Page').",
    )
    page_type = Char(
        max_length=50,
        required=True,
        unique=True,
        index=True,
        description="Page Type",
        hint="Stamped on the WebPage. Its sentinel slug is __<page type>__ ('shop' -> /__shop__).",
    )
    route = Char(
        max_length=200,
        required=True,
        description="Public Path",
        hint="Where visitors reach it ('/shop', '/blog'). Also how a preview click finds the page.",
    )
    core_section = Char(
        max_length=100,
        required=True,
        description="Core Section",
        hint=(
            "Section template identifier for the live content — the product grid, the post "
            "list. Locked: it is what makes this page that page."
        ),
    )
    companion_sections = JSON(
        default=[],
        description="Starting Sections",
        hint=(
            "Section template identifiers seeded around the core the first time the page is "
            "created. Ordinary sections afterwards — the owner may delete them for good."
        ),
    )
    sequence = Integer(default=10, description="Sequence")

    async def available(cls):
        """Every registered template page, in order.

        Readable by the public and portal groups like every other model a page's chrome is
        composed from (security.yaml) — this is module-declared vocabulary, the same on every
        install: which page types exist and at what route.
        """
        return await cls.filter(active=True).all()

    async def for_route(cls, path):
        """The template page served at `path`, or None.

        Matching is exact on the declared route, plus the sentinel slug the builder previews
        it at — the two spellings of one page. Deliberately not a prefix match: `/blog` must
        not claim `/blog/my-post`, which is a post and has its own record.
        """
        cleaned = (path or "").split("?")[0].split("#")[0].rstrip("/") or "/"
        for entry in await cls.available():
            if cleaned == (entry.route or "").rstrip("/") or cleaned == f"/__{entry.page_type}__":
                return entry
        return None


class WebsiteTemplatePages(Model):
    """Website's side of the registry: find — or provision — a template page for this site."""

    __inherit__ = "Website"

    async def get_template_page(self, page_type: str):
        """The editable page this site serves for `page_type`, created if it is missing.

        Idempotent and self-healing, because both halves go missing in practice: a site
        created before an app was installed has no page at all, and a core section can be
        deleted from the builder like any other — leaving a shop page with no shop on it.
        The core is therefore re-seeded whenever it is absent; the companions are not, since
        deleting the reviews block has to mean the store has no reviews block, not that it
        comes back on the next request.
        """
        Registry = get_model("WebsiteTemplatePage")
        WebPage = get_model("WebPage")
        WebsitePageSection = get_model("WebsitePageSection")

        entry = await Registry.filter(page_type__eq=page_type, active=True).first()
        if not entry:
            return None

        # Provisioning is the part that needs authority a visitor does not have: a public
        # request may be the first one to ask this site for its shop page.
        with elevate():
            page = await WebPage.filter(website__id__eq=self.id, page_type__eq=page_type).first()
            page_created = False
            if not page:
                page = (
                    await WebPage.create(
                        name=entry.name,
                        slug=f"__{page_type}__",
                        website=self.id,
                        page_type=page_type,
                        published=True,
                    )
                )[0]
                page_created = True

            core = await WebsitePageSection.filter(
                page__id__eq=page.id, template_identifier__eq=entry.core_section
            ).first()
            if not core:
                await WebsitePageSection.create_from_template(
                    template_identifier=entry.core_section,
                    page_id=page.id,
                    order=1,
                )

            if page_created:
                for offset, identifier in enumerate(entry.companion_sections or [], start=2):
                    await WebsitePageSection.create_from_template(
                        template_identifier=identifier,
                        page_id=page.id,
                        order=offset,
                    )
        return page
