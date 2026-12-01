# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.modules.core.models._client_actions import app_reload


class ModuleUninstallWizard(Model):
    """The removal preview behind every Uninstall button on the Apps screen.

    An uninstall is never confined to the app that was clicked: everything installed that
    depends on it comes down too, transitively, and each removal drops that module's
    tables. Nothing on the button says so, which made Uninstall a click whose real blast
    radius was invisible until after it had happened. This wizard is that missing step —
    it names every app in the chain and which selection dragged it in, and removes nothing
    until confirmed.

    The chain shown here is computed by `Module.expand_uninstall_chain`, the same walk the
    uninstall itself runs, so the preview cannot describe a removal different from the one
    it performs.
    """

    _transient = True
    _verbose_name = "Remove Apps"

    summary = Text(description="Summary", readonly=True)
    lines = OneToMany(
        "ModuleUninstallLine",
        related_name="wizard",
        description="Apps to remove",
    )

    @staticmethod
    def _active_ids(context):
        """The Module ids this wizard was opened for, from either ctx spelling."""
        context = context or {}
        active_ids = context.get("active_ids")
        if active_ids:
            return list(active_ids)
        active_id = context.get("active_id")
        return [active_id] if active_id else []

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)

        active_ids = cls._active_ids(context)
        if not active_ids:
            return defaults

        Module = get_model("Module")
        selected = (
            await Module.filter(id__in=active_ids)
            .with_fields("id", "identifier", "name", "state")
            .all()
        )
        installed = (
            await Module.filter(state="Installed")
            .with_fields("id", "identifier", "name", "dependencies")
            .all()
        )
        name_by_identifier = {module.identifier: module.name for module in installed}

        seeds = [module.identifier for module in selected]
        chain = Module.expand_uninstall_chain(seeds, installed)

        ModuleUninstallLine = get_model("ModuleUninstallLine")
        rows = []
        for identifier, pulled_in_by in chain.items():
            rows.append(
                await ModuleUninstallLine.new(
                    {
                        "app_name": name_by_identifier.get(identifier, identifier),
                        "technical_name": identifier,
                        "reason": (
                            t("Selected")
                            if pulled_in_by is None
                            else t(
                                "Depends on {app}",
                                app=name_by_identifier.get(pulled_in_by, pulled_in_by),
                            )
                        ),
                    },
                    init_mode=False,
                    _skip_defaults=True,
                )
            )
        defaults["lines"] = rows

        # The headline is the count the user did NOT choose — that is the whole reason
        # this screen exists, so it leads rather than hiding at the bottom of a list.
        dependents = len(chain) - len(set(seeds))
        if dependents == 1:
            defaults["summary"] = t(
                "One other installed app depends on your selection and will be removed "
                "with it. Removing an app deletes its data, and that cannot be undone."
            )
        elif dependents:
            defaults["summary"] = t(
                "{count} other installed apps depend on your selection and will be "
                "removed with it. Removing an app deletes its data, and that cannot "
                "be undone.",
                count=dependents,
            )
        else:
            defaults["summary"] = t(
                "Nothing else installed depends on this selection. Removing an app "
                "deletes its data, and that cannot be undone."
            )
        return defaults

    async def action_confirm(self):
        active_ids = type(self)._active_ids(self.ctx)
        if not active_ids:
            raise UserError(t("Nothing was selected to remove."))

        Module = get_model("Module")
        # Re-read against live state: an app may have been removed by someone else, or by
        # a chain the user confirmed a moment ago, since this wizard opened.
        modules = await Module.filter(id__in=active_ids, state="Installed").all()
        modules = list(modules)
        if not modules:
            raise UserError(t("The selected apps are no longer installed."))

        names = [module.name for module in modules]
        # Expands to the dependents again on its way through — the same chain previewed.
        await Module.uninstall_modules(modules)
        return app_reload(t("Removed {apps}.", apps=summarize_list(names)))


class ModuleUninstallLine(Model):
    """One app in the removal preview. Display only — nothing here is editable."""

    _transient = True
    _verbose_name = "App To Remove"
    _name_field = "app_name"

    wizard = ManyToOne(
        "ModuleUninstallWizard",
        related_name="lines",
        on_delete="CASCADE",
    )
    app_name = Char(max_length=128, description="App", readonly=True)
    technical_name = Char(max_length=64, description="Technical Name", readonly=True)
    reason = Char(max_length=128, description="Reason", readonly=True)
