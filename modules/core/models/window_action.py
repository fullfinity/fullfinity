# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WindowAction(Model):
    _verbose_name = "Action"
    name = Char(max_length=255, required=True)
    model = ManyToOne(
        "ModelRegistry",
        related_name="window_actions",
        on_delete="CASCADE",
        required=True,
        # An action opens a view onto records a user works with. A junction table has no
        # views and is never navigated to directly.
        filter="Q(is_through_table=False)",
    )
    module = Char(max_length=255, required=True)
    window = Selection(
        choices=["New Window", "Current Window"], default="Current Window", max_length=100, required=True
    )
    # WHAT OPENING THIS DOES. "Window" renders views of a model inside the app shell;
    # "Client" renders a named component inside it. "Route" leaves the shell entirely and
    # navigates to `route` — for a surface that is not a view of the shell at all.
    #
    # The operator kiosks are why it exists. Rendered as Client actions they were fullscreen
    # takeovers painted OVER a live shell, so a till or a scanner booted the whole back
    # office first (chat presence, the activity stream, onboarding, a push subscription) and
    # then kept it running underneath, polling once a minute on a screen nobody could see it
    # on — on devices whose whole point is to keep working with no connection. A menu could
    # not point anywhere else: it points at an action, and an action could only be a view.
    type = Selection(choices=["Window", "Client", "Route"], default="Window", max_length=100, required=True)
    client_action = Char(max_length=100)
    # WHERE a Route action goes. Either an in-app path — "/app/shopfloor", navigated
    # without a page load — or an absolute http:// or https:// URL, which LEAVES the app.
    # An external
    # one honours `window` above: "New Window" opens a tab, "Current Window" replaces the
    # page, which is the same choice that field already governs everywhere else.
    route = Char(max_length=255, description="Route")
    action_ctx = JSON()
    limit = Integer(default=100)
    global_filter = Text(required=False)
    groups = ManyToMany("Group", related_name="actions", through="FkActionGroup")
    # Only a Search view can serve as one — unscoped, the picker offered every view in the
    # system, Forms and Lists included.
    search_view = ManyToOne("UiView", related_name="default_search_actions", on_delete="SET NULL",
                            filter="Q(type='Search')")
    views = ManyToMany("UiView", related_name="actions", through="FkActionViews")
    # Action HELP shown in the titlebar help popover (opt-in). Empty by default so the
    # popover only appears when an action author writes real help. (These fields used to
    # default to empty-state copy and drive the "no records" view — that coupling was
    # wrong; empty-state text is now generic and view-owned. See views/onboarding docs.)
    help_icon = Char(max_length=255, default="CircleHelp")  # icon for the popover trigger
    help_title = Text()
    help_message = Text()
    modes = Char(max_length=255)

    @Model.validate("type", "route")
    def validate_route(self):
        """A Route action must actually name somewhere reachable.

        Both failures are silent without this. A `Route` with no `route` navigates to
        nothing and the menu item does nothing at all. A route that is neither an in-app
        path nor an absolute URL — "example.com", say — is read as a relative path, so it
        navigates to something like /app/example.com: no error, no console, just the wrong
        page. And `javascript:` is refused outright rather than left as a scheme this could
        one day be talked into executing.
        """
        if (self.type or "") != "Route":
            return
        route = (self.route or "").strip()
        if not route:
            raise ValidationError(t("A Route action needs a route to open."))
        if route.startswith("/"):
            return
        if route.startswith("http://") or route.startswith("https://"):
            return
        raise ValidationError(
            t(
                "A route must be an in-app path starting with / or a full web address "
                "beginning http:// or https:// — {route} is neither.",
                route=route,
            )
        )

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import validate_references_or_raise
        from fullfinity.engine.context import env_ctx
        await validate_references_or_raise(result, env_ctx.get())

        # These rows are carried in the composed action payload the browser caches by the
        # UI-metadata version; a change that skipped this would go unseen until a deploy.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import validate_references_or_raise
        from fullfinity.engine.context import env_ctx
        await validate_references_or_raise(records, env_ctx.get(), only_fields=set(vals))

        # Menu visibility is decided against the model each menu's action opens, resolved
        # once and cached with the menus. Re-pointing an action at another model moves that
        # answer without touching a menu, so the cache has to be dropped here or the
        # navigation keeps deciding against the old model.
        if "model" in vals:
            from fullfinity.engine.ormcache import menu_cache

            menu_cache.invalidate()

        # These rows are carried in the composed action payload the browser caches by the
        # UI-metadata version; a change that skipped this would go unseen until a deploy.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result


class FkActionGroup(Model):
    window_action = ManyToOne("WindowAction", related_name="action_groups", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="group_actions", on_delete="CASCADE")


class FkActionViews(Model):
    window_action = ManyToOne("WindowAction", related_name="action_views", on_delete="CASCADE")
    ui_view = ManyToOne("UiView", related_name="view_actions", on_delete="CASCADE")
