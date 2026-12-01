# SPDX-License-Identifier: Apache-2.0
"""Industry presets and the first-run setup they drive.

A new database opens on one screen for its administrator: pick the kind of business it is,
confirm the country, and the apps that business runs on are installed with the settings it
would choose anyway. A preset is ordinary data, so any module — a partner's vertical
included — can ship one in its `data/` folder.

A preset is applied ONCE and leaves nothing behind that later code consults. What it
produces is apps installed through the normal install path and settings saved through the
normal settings save, both of which the administrator can see and change afterwards. The
industry that was chosen is recorded as a fact, never as a mode: no code may branch on it,
because a business that changes would be stuck with behaviour no setting can undo.
"""
from datetime import datetime, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ..first_run import read_setup_state, setup_pending, write_setup_state
from ._client_actions import app_reload


def _require_admin():
    env = env_ctx.get()
    if "core_admin" not in (env.user_data or {}).get("group_names", []):
        raise AccessError(t("Only an administrator can set up this database."))


class IndustryPreset(Model):
    """A kind of business, and what setting one up installs and turns on."""

    _verbose_name = "Industry Preset"
    _order_by = ["sequence ASC", "id ASC"]

    name = Char(max_length=128, required=True, description="Name", translate=True)
    description = Text(
        description="Description",
        translate=True,
        hint="One sentence under the name on the setup screen, saying who this is for.",
    )
    icon = Char(max_length=64, description="Icon")
    sequence = Integer(default=10, description="Sequence")
    apps = JSON(
        default=[],
        description="Apps",
        hint="The apps this kind of business runs on, by module identifier. Only apps a user "
        "would open from the app launcher — what they depend on, and the connectors between "
        "them, install by themselves.",
    )
    settings = JSON(
        default={},
        description="Settings",
        hint="Settings saved once the apps are installed, as setting name → value. Each is an "
        "ordinary setting on the Settings screen, so it can be changed afterwards.",
    )
    active = Boolean(default=True, description="Active")

    # ------------------------------------------------------------------ validation

    async def create(cls, records):
        for record in records:
            await cls._validate_definition(record.get("apps"), record.get("settings"))
        return await super().create(records)

    async def update(cls, records, **vals):
        if "apps" in vals or "settings" in vals:
            for record in records:
                await cls._validate_definition(
                    vals["apps"] if "apps" in vals else record.apps,
                    vals["settings"] if "settings" in vals else record.settings,
                )
        return await super().update(records, **vals)

    async def _validate_definition(cls, apps, settings):
        """A preset that names something that is not an app fails here, when it is loaded —
        not on a customer's first day, when the screen would quietly install less than it
        showed."""
        apps = apps or []
        settings = settings or {}
        if not isinstance(apps, list) or not all(isinstance(a, str) for a in apps):
            raise ValidationError(t("Apps must be a list of app identifiers."))
        if not isinstance(settings, dict):
            raise ValidationError(t("Settings must map each setting to its value."))
        if not apps:
            return
        found = {
            m.identifier: m
            for m in await get_model("Module").filter(identifier__in=apps).with_fields(
                "id", "identifier", "application"
            ).all()
        }
        missing = [a for a in apps if a not in found]
        if missing:
            raise ValidationError(
                t("This server has no app called {apps}.", apps=summarize_list(missing))
            )
        not_apps = [a for a in apps if not found[a].application]
        if not_apps:
            raise ValidationError(
                t(
                    "{apps} cannot be listed: only an app a user opens from the app launcher "
                    "belongs in a preset. What it depends on installs by itself.",
                    apps=summarize_list(not_apps),
                )
            )

    # ------------------------------------------------------------------ first run

    @Model.client_callable
    async def setup_state(cls):
        """Everything the first-run screen draws, in one call."""
        _require_admin()
        from fullfinity.engine.licensing import _enterprise_licensed, is_enterprise_module

        env = env_ctx.get()
        state = await read_setup_state()
        licensed = await _enterprise_licensed(env)

        presets = await cls.filter(active=True).all()
        modules = await get_model("Module").filter(application=True).order_by("name ASC").all()

        company = await get_model("Company").filter(id=env.company_id).first()
        country = None
        if company is not None and company.country_id:
            await company.fetch_related("country")
            country = {"id": company.country.id, "name": company.country.name}
        countries = await get_model("Country").filter().with_fields("id", "name").order_by("name ASC").all()

        return {
            "pending": await setup_pending(),
            "preselect": state.get("preselect"),
            "licensed": licensed,
            "presets": [
                {
                    "identifier": p.identifier,
                    "name": p.name,
                    "description": p.description or "",
                    "icon": p.icon or "Building2",
                    "apps": list(p.apps or []),
                }
                for p in presets
            ],
            "apps": [
                {
                    "identifier": m.identifier,
                    "name": m.name,
                    "description": m.description or "",
                    "icon": m.icon,
                    "color": m.color,
                    "enterprise": is_enterprise_module(m.identifier),
                    "installed": m.state == "Installed",
                }
                for m in modules
            ],
            "country": country,
            "countries": [{"id": c.id, "name": c.name} for c in countries],
        }

    @Model.client_callable
    async def apply_setup(cls, presets=None, apps=None, country=None):
        """Install `apps`, adopt `country`, then save the chosen presets' settings.

        `apps` is the final list the administrator confirmed — the presets' apps with any they
        removed taken out and any they added put in. `presets` says which presets were chosen,
        for their settings and for the record."""
        _require_admin()
        from fullfinity.engine.licensing import _enterprise_licensed, is_enterprise_module

        env = env_ctx.get()
        presets = list(presets or [])
        apps = list(dict.fromkeys(apps or []))

        chosen = await cls.filter(identifier__in=presets).all() if presets else []
        unknown = sorted(set(presets) - {p.identifier for p in chosen})
        if unknown:
            raise UserError(t("These industries are not available: {names}.", names=summarize_list(unknown)))

        Module = get_model("Module")
        modules = await Module.filter(identifier__in=apps).all() if apps else []
        found = {m.identifier: m for m in modules}
        missing = [a for a in apps if a not in found]
        if missing:
            raise UserError(t("These apps are not available: {apps}.", apps=summarize_list(missing)))
        not_apps = [m.name for m in modules if not m.application]
        if not_apps:
            raise UserError(t("Only apps can be chosen here, not {names}.", names=summarize_list(not_apps)))

        licensed = await _enterprise_licensed(env)
        if not licensed:
            locked = [m.name for m in modules if is_enterprise_module(m.identifier)]
            if locked:
                raise UserError(
                    t(
                        "{apps} need an Enterprise license. Leave them out for now, or activate "
                        "a license first.",
                        apps=summarize_list(locked),
                    )
                )

        Company = get_model("Company")
        company = await Company.filter(id=env.company_id).first()

        # The country first: an accounting app installed below adopts the package of the
        # country its company is in at that moment.
        if country and company is not None and company.country_id != country:
            target = await get_model("Country").filter(id=country).first()
            if target is None:
                raise UserError(t("That country is not available."))
            await company.update(country=target)

        pending = [m for m in modules if m.state != "Installed"]
        if pending:
            await Module.install_modules(pending, cli_mode=False)

        await cls._save_preset_settings(chosen, licensed)

        if company is not None:
            await Company.adopt_first_run_setup(company)

        await write_setup_state(
            {
                "pending": False,
                "industries": [p.identifier for p in chosen],
                "completed": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        )

        if pending:
            return app_reload(
                t_plural(
                    "{count} app is installed and ready.",
                    "{count} apps are installed and ready.",
                    count=len(pending),
                )
            )
        return app_reload(t("Your database is set up."))

    async def _save_preset_settings(cls, chosen, licensed):
        """Save the chosen presets' settings through the ordinary settings save — the same
        write, authorization and install-on-toggle path as pressing Save on the Settings
        screen. A setting whose app was left out does not exist on this database and is
        skipped; a toggle that would install an Enterprise add-on is skipped while unlicensed,
        exactly as the Settings screen would refuse it."""
        from fullfinity.engine.licensing import is_enterprise_module

        merged = {}
        for preset in chosen:
            merged.update(preset.settings or {})
        if not merged:
            return

        Configuration = get_model("Configuration")
        fields = Configuration.get_fields()
        vals = {}
        for name, value in merged.items():
            field = fields.get(name)
            if field is None:
                continue
            if field.installs_app and not licensed and is_enterprise_module(field.installs_app):
                continue
            vals[name] = value
        if not vals:
            return
        config = await Configuration.new(vals)
        await config.action_save()

    @Model.client_callable
    async def skip_setup(cls):
        """Leave the database as it is — the Apps screen is where apps are added later."""
        _require_admin()
        await write_setup_state(
            {
                "pending": False,
                "skipped": True,
                "completed": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        )
        return None
