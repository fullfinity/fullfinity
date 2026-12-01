# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WebsiteRedirect(Model):
    """An admin-managed URL redirect (301/302).

    Used for moved/renamed pages: a request whose path matches `source_path` is
    sent to `destination` before any page lookup. A redirect with no `website`
    applies to every site; a website-scoped one wins for that site.
    """

    _verbose_name = "Website Redirect"
    _name_field = "source_path"
    _order_by = ["source_path ASC"]

    active = Boolean(default=True, description="Active")
    website = ManyToOne(
        "Website",
        related_name="redirects",
        description="Website",
        on_delete="CASCADE",
        hint="Leave empty to apply the redirect to all websites.",
    )
    source_path = Char(
        max_length=500,
        required=True,
        description="From Path",
        hint="The old path to redirect from, e.g. /old-page (leading slash optional).",
    )
    destination = Char(
        max_length=1000,
        required=True,
        description="To",
        hint="Target path (/new-page) or absolute URL (https://...).",
    )
    redirect_type = Selection(
        choices=["301", "302"],
        default="301",
        max_length=3,
        description="Type",
        hint="301 = permanent (SEO-preserving), 302 = temporary.",
    )
