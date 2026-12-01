# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WebsiteBlog(Model):
    """Blog display settings — per WEBSITE, not per company.

    These are properties of a SITE, in the same way its theme, header, footer and brand are:
    an install can host several websites, and whether a post carries a sidebar is a decision
    each of them makes for itself. They started life on `Configuration`, which stores against
    Params/CompanyConfig — company-wide — so two sites on one install could not have differed,
    and the settings sat in a different store from every panel beside them in the builder.
    """

    __inherit__ = "Website"

    blog_show_sidebar = Boolean(
        default=True,
        description="Show Blog Sidebar",
        hint="The column beside a post carrying categories and recent posts. Off gives a "
             "single reading column.",
    )
    blog_show_categories = Boolean(
        default=True,
        description="Show Categories",
        hint="List the blog's categories in the sidebar.",
    )
    blog_show_recent_posts = Boolean(
        default=True,
        description="Show Recent Posts",
        hint="List the most recent posts in the sidebar.",
    )
    blog_show_tags = Boolean(
        default=True,
        description="Show Tags",
        hint="The tag row under a post's body.",
    )
    blog_show_share = Boolean(
        default=True,
        description="Show Share Links",
        hint="Twitter, LinkedIn and Facebook links under a post.",
    )
    blog_show_comments = Boolean(
        default=True,
        description="Allow Comments",
        hint="Show the comment thread and the form beneath a post. Off hides both, and "
             "existing comments stay in the database.",
    )

    async def _translatable_owners(self) -> list:
        """The site's posts, beside its pages: Translate All Pages translates each one onto
        itself, as the post's own Translate button does."""
        owners = await super()._translatable_owners()
        posts = await get_model("BlogPost").filter(website=self.id).prefetch_related("sections").all()
        return owners + [(post, post.sections or []) for post in posts]
