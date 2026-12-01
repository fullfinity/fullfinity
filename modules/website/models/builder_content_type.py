# SPDX-License-Identifier: Apache-2.0
"""The page builder's registry of editable content types.

The builder edits a web page, a blog post, a lesson and a product page — four models
that share nothing but an ordered list of page-builder sections. Each one used to be
taught to the builder by hand: its own route, its own loader, its own branch in the
preview-URL, section-FK and settings-save paths. That made "which of these four is
this?" a question asked in six places, and it put the whole feature out of reach of
any module that wasn't one of the four.

A module now DECLARES its content type as a record here (a ``data/`` YAML seed, like
a section template) and implements four methods on the model that owns the content:

``builder_payload()`` (instance)
    Everything the builder needs to open the record. Returns::

        {
          "name": "My Post",              # the record's title, as edited in the panel
          "slug": "my-post",              # raw slug (no route prefix)
          "website": {"id": 1, "identifier": "main", "name": "…"} | None,
          "preview_path": "/blog/my-post",   # the PUBLIC path the preview iframe loads
          "sections_owner": {"field": "blog_post", "id": 12},
          "shared_sections_owner": {"field": "page", "id": 3},   # optional
          "section_scopes": [...],                               # optional
          "publish": {"kind": "switch"|"select"|"none", "value": …, "choices": [...]},
          "seo": {"meta_title": …, "meta_description": …, "og_image": …, "noindex": bool},
          "seo_placeholders": {"meta_title": …, "meta_description": …},   # optional
          "labels": {"name": "Title", "slug_placeholder": "my-post"},     # optional
          "slug_locked": False,           # optional; a URL the app owns
        }

    ``sections_owner`` is deliberately separate from the record itself, and names where a
    NEW section is written. Every ordinary type points it back at itself.

    A type whose page is drawn from a layout shared with other records declares
    ``shared_sections_owner`` as well — the product page is the case: its five structural
    bands live on the one ``__product__`` template while a size chart or an installation
    video belongs to the single product. The builder then reads sections from BOTH owners,
    merges them by ``order``, and marks which are shared, so removing a shared band still
    reads as the storefront-wide act it is.

    ``section_scopes`` is what the Add Section chooser offers when there are two owners:
    ``[{"key", "owner": "sections_owner"|"shared_sections_owner", "label", "hint",
    "default": bool}]``. Declaring the choice — rather than picking one silently — is the
    point: both "just this record" and "every record" are legitimate, and which one a click
    performed was previously unknowable until after the fact.

``builder_save_settings(values)`` (instance)
    Writes the settings panel back. ``values`` arrives normalised — ``name``, ``slug``,
    ``meta_title``, ``meta_description``, ``og_image``, ``noindex``, ``publish`` — and the
    model maps them onto its own field names.

``builder_list(website_id)`` (class)
    Rows for the builder's Pages sidebar: ``[{"id", "name", "slug"}]``. Only called for a
    type with ``list_in_sidebar``.

``builder_resolve(website_id, path)`` (class)
    The inverse of ``builder_payload``'s ``preview_path``: given a public path a visitor
    clicked in the preview, the record id this type would serve it with, or ``None``. This
    is what makes the preview navigable — a click on "Pricing" in the site's own menu opens
    that page for editing, the way a visitor would reach it. Answer ``None`` for a path that
    is not yours; never guess.

``builder_create(website_id, name, slug, add_to_menu)`` (class)
    Creates a record from the sidebar's "new" menu. Only called for a type with
    ``can_create``.

All four are invoked through the ordinary execute endpoint, so they run as the logged-in
user with that model's own access rules applied — a type declared here grants no reach
its model doesn't already have.
"""

from fullfinity.engine.base import *


class WebsiteBuilderContentType(Model):
    _verbose_name = "Builder Content Type"
    _order_by = ["sequence ASC", "name ASC"]

    active = Boolean(default=True, description="Active")

    name = Char(
        max_length=100,
        required=True,
        description="Name",
        hint="Singular label shown in the builder ('Blog Post'). Its plural names the sidebar group.",
    )
    plural_name = Char(
        max_length=100,
        description="Plural Name",
        hint="Sidebar group heading. Falls back to the name with an 's'.",
    )
    identifier = Char(
        max_length=50,
        required=True,
        unique=True,
        index=True,
        description="URL Segment",
        hint="The builder opens this type at /app/website/page-builder/<segment>/<id>.",
    )
    model = Char(
        max_length=100,
        required=True,
        description="Model",
        hint="The model that owns the content and implements the builder_* methods.",
    )
    section_field = Char(
        max_length=100,
        required=True,
        description="Section Field",
        hint="The relation on Web Page Layout that attaches a section to this content.",
    )
    icon = Char(
        max_length=50,
        default="FileText",
        description="Icon",
        hint="Icon name shown beside this type's rows in the builder sidebar.",
    )
    sequence = Integer(default=10, description="Sequence")

    list_in_sidebar = Boolean(
        default=False,
        description="List in Sidebar",
        hint="Show this type's records in the builder's Pages sidebar.",
    )
    can_create = Boolean(
        default=False,
        description="Creatable in Builder",
        hint="Offer this type in the sidebar's 'new' menu.",
    )
    site_section = Char(
        max_length=200,
        description="Site Section",
        hint="The public path this type owns, such as /blog. On the live site, the toolbar's "
        "New button creates one of these anywhere under it.",
    )
    supports_menu_link = Boolean(
        default=False,
        description="Offer Menu Link",
        hint="Offer 'add to navigation menu' when creating a record of this type.",
    )
    close_action = Char(
        max_length=200,
        description="Close Action",
        hint="Where the builder's back button lands, as '<root_menu>/<action>'.",
    )

    source_module = ManyToOne(
        "Module",
        related_name="builder_content_types",
        on_delete="CASCADE",
        required=True,
        description="Source Module",
        hint="The module that declares this type. Uninstalling it retires the type.",
    )

    async def available(cls):
        """The content types the builder can actually open right now.

        A type is declared by a ``data/`` seed, and uninstalling that module leaves the
        seeded row behind pointing at a model that no longer exists — so the installed
        state of the declaring module is part of the query, not an afterthought. This is
        the generalisation of the per-type "is the blog module installed?" probe the
        builder used to run before listing blog posts.
        """
        return await cls.filter(source_module__state__eq="Installed").order_by("sequence ASC", "name ASC").all()

    async def resolve_path(cls, website_id, path):
        """Which content type serves this public path, and with which record.

        The inverse of a page's `preview_path`, asked of every installed type in turn — the
        server-side twin of the loop the builder runs when a link is clicked in the preview.
        It exists because more than one surface needs the answer: the preview's click-to-edit
        has it, and the admin toolbar on the live site needs it too. That toolbar used to
        assume every page was a `WebPage`, so on a blog post it reported the publish state and
        edit link of a record that was not the one on screen.

        Returns `{"identifier", "model", "id"}`, or None when no type claims the path — a
        cart or a checkout is a real page with no record behind it, and saying so is the
        honest answer.
        """
        for content_type in await cls.available():
            model = get_model(content_type.model)
            hit = await model.builder_resolve(website_id, path)
            if hit and hit.get("id"):
                return {
                    "identifier": content_type.identifier,
                    "model": content_type.model,
                    "id": hit["id"],
                }
        return None

    async def creatable_at(cls, path, record_identifier=None):
        """What the live-site toolbar's "New …" button creates on this path, or None.

        Context decides it, in this order:

        1. The type whose ``site_section`` contains the path — on /blog, and on any post
           under it, "new" means a new post, even though the /blog listing itself is a
           WebPage. The longest declared section wins, so a narrower one can sit inside a
           broader one.
        2. Otherwise the type of the record on screen (a plain page offers a new page).
        3. Otherwise nothing. A surface with no website content behind it — the customer
           portal, the cart, checkout — has nothing a "new page" would be a sibling of,
           so the button is absent rather than guessing.

        Only a ``can_create`` type is ever offered: creation goes through that type's own
        ``builder_create``, exactly as the builder's sidebar does.
        """
        clean = "/" + (path or "/").split("?")[0].split("#")[0].strip("/")
        creatable = [ct for ct in await cls.available() if ct.can_create]

        def _owns(section):
            section = "/" + section.strip("/")
            return clean == section or clean.startswith(section.rstrip("/") + "/")

        claimed = [ct for ct in creatable if ct.site_section and _owns(ct.site_section)]
        if claimed:
            choice = max(claimed, key=lambda ct: len(ct.site_section.strip("/")))
        else:
            choice = next((ct for ct in creatable if ct.identifier == record_identifier), None)
        if not choice:
            return None
        return {
            "identifier": choice.identifier,
            "model": choice.model,
            "name": choice.name,
        }

    def image_write_value(cls, value):
        """What the settings panel's image control sends, ready to store on a `File`.

        The panel edits a picture by PICKING one, so it hands back the `{id, url}` reference
        it was given rather than text. The id is the identity and the url is only how the
        picture is shown: a File's url is signed and expires, so it differs on every read —
        which is why a type that stored the url ended up fetching a fresh copy of the same
        image on every save, and why its panel showed the author a signed link and invited
        them to type another.

        Returns the reference unchanged for `File` to resolve, `""` for "no image" (which is
        how a File field is cleared — a null id would leave the old attachment attached), or
        a bare string untouched, since an external URL is a legitimate answer and a client
        that predates the picker still sends one.
        """
        if isinstance(value, dict):
            return value if value.get("id") else ""
        return value or ""

    def image_url_value(cls, value):
        """The same pick, for a type that stores a URL STRING rather than a File.

        A social image may legitimately point anywhere, so those fields are plain URLs — but
        the url the picker carries is the signed, expiring one, and storing that means the
        card stops resolving once the signature lapses. The attachment's own address is
        stable and needs no signature (the filestore serves a public attachment unsigned),
        so a pick is stored by id and only a typed-in address is stored verbatim.
        """
        if isinstance(value, dict):
            return f"/filestore/view/{value['id']}" if value.get("id") else ""
        return value or ""
