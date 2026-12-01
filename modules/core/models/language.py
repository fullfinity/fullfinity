# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.models import ValidationError
from fullfinity.engine.translation import expand_plural_catalog


def merge_catalogs(catalogs: dict[str, dict[str, str]]) -> dict[str, tuple[str, str]]:
    """Collapse per-module translation catalogs into one {source: (value, module)} map.

    Every module extracts the strings it uses, so common text ("Company", "Name",
    "Description") appears in several catalogs at once — but a translation is stored once
    per (language, source string), not once per module. Feeding the raw catalogs to a bulk
    create therefore violates that uniqueness and aborts the whole language activation.

    The first module carrying a string owns it, so pass the catalogs in a stable order
    (they are read alphabetically) or the winner of a disagreement changes run to run.
    """
    merged: dict[str, tuple[str, str]] = {}
    for module_name, catalog in catalogs.items():
        for source_text, translated_value in catalog.items():
            if source_text in merged:
                continue
            merged[source_text] = (translated_value, module_name)
    return merged


class Language(Model):
    _verbose_name = "Language"
    _table_name = "syslanguage"

    SOURCE_LANGUAGE = "en"  # English US is the source language

    code = Char(max_length=10, index=True, required=True, searchable=True)
    name = Char(max_length=255, required=True)
    native_name = Char(
        max_length=255,
        description="Native Name",
        hint=(
            "The language's name written in that language — العربية, Deutsch, 日本語. This is "
            "what the language picker shows, because somebody switching TO a language cannot "
            "yet read the one they are switching FROM."
        ),
        searchable=True,
    )
    active = Boolean(
        default=False,
        description="Enabled",
        hint="Offer this language to users and load its translations. Languages must be enabled explicitly.",
    )
    direction = Selection(choices=["ltr", "rtl"], default="ltr", description="Text direction")

    # Locale formats
    date_format = Char(max_length=20, default="DD/MM/YYYY", description="Date format", required=True)
    time_format = Char(max_length=20, default="HH:mm", description="Time format")
    decimal_separator = Char(max_length=5, default=".", description="Decimal separator")
    thousands_separator = Char(max_length=5, default=",", description="Thousands separator")
    grouping = Char(
        max_length=10,
        default="3",
        required=True,
        description="Digit grouping",
        hint=(
            "Group sizes counted from the right, separated by semicolons; the last size "
            'repeats. "3" gives 12,345,678. "3;2" gives the South Asian 1,23,45,678.'
        ),
    )

    async def get_display_name(self):
        """Endonym first, English name in parentheses — "العربية (Arabic)".

        A language picker is the one list a user reads BEFORE the interface speaks their
        language, so naming the entries in English is circular: finding "Arabic" requires
        enough English to know that is what your language is called in English. The endonym
        leads because it is the half that person can read; the English name stays for the
        admin enabling languages, who may not read the script.

        This is `get_display_name`, not a method called `display_name`. The engine declares
        `display_name` on every model as `store=False, calculate="get_display_name"`, so a
        plain `display_name()` is never consulted by anything — which is why the "Language
        Name (code)" this model used to define appeared in no picker, breadcrumb or relation
        cell in the product.
        """
        for record in self:
            native = (record.native_name or "").strip()
            record.display_name = (
                f"{native} ({record.name})" if native and native != record.name else record.name
            )

    async def update(cls, records, **vals):
        """Guard the source language's IDENTITY, and load translations on activation.

        This used to refuse every write to the English row, which is far wider than the thing
        worth protecting — and the schema layer pays for that width: an additive migration
        backfills a newly-added required field through `update()`, so adding one to this model
        raised here, left the column NULL on English, and aborted the whole upgrade with a
        deferred NOT NULL that could never be enforced. Every future required field on Language
        would have hit it.

        What must not change is what makes the row the SOURCE: its code, and the fact that it
        is enabled (every catalog is keyed by English text, and the UI has nothing to fall back
        to). Its formats — date, time, separators, grouping — are ordinary locale settings, and
        an admin wanting US English with day-first dates is a legitimate edit, not an attack on
        the pipeline. Comparing against the incoming value rather than the field's presence
        keeps an idempotent re-import of the seed row from raising.
        """
        for record in records:
            if record.code != cls.SOURCE_LANGUAGE:
                continue
            if vals.get("code", cls.SOURCE_LANGUAGE) != cls.SOURCE_LANGUAGE:
                raise ValidationError(t("The source language's code cannot be changed."))
            if "active" in vals and not vals["active"]:
                raise ValidationError(t("The source language cannot be disabled."))

        # Check if language is being activated
        activating_records = []
        if "active" in vals and vals["active"]:
            for record in records:
                was_active = record._original_data.get("active", False)
                if not was_active and record.code != cls.SOURCE_LANGUAGE:
                    activating_records.append(record)

        result = await super().update(records, **vals)

        # Load translations for newly activated languages
        for record in activating_records:
            await record._load_translations()

        return result

    async def _load_translations(self):
        """Internal method to load translations from i18n/*.json files."""
        import json
        from pathlib import Path

        # Get installed modules from database
        Module = get_model("Module")
        installed_modules = await Module.filter(state__eq="Installed").all()
        # Extract folder names from module paths (e.g., "fullfinity/modules/core" -> "core")
        installed_folders = {m.path.split("/")[-1] for m in installed_modules if m.path}

        # BOTH module trees. This used to be `fullfinity/modules` alone, so every
        # licensed app's catalog was ignored: the files could exist, be committed and be
        # perfectly valid, and enabling the language still loaded nothing from them —
        # silently, because a missing i18n file is a normal skip. Enterprise is roughly a
        # third of the translatable strings in the product.
        fullfinity_root = Path(__file__).parent.parent.parent.parent
        module_roots = [fullfinity_root / "modules", fullfinity_root / "enterprise"]

        Translation = get_model("Translation")

        # Get all existing translations for this language in one query.
        # Keyed by `key`, which is what (language, key) is unique on.
        existing_translations = await Translation.filter(language__id__eq=self.id).all()
        existing_map = {t.key: t for t in existing_translations}

        # Read every installed module's catalog for this language. Sorted so that a string
        # several modules carry always lands with the same value (see merge_catalogs).
        catalogs = {}
        module_dirs = sorted(
            (d for root in module_roots if root.is_dir() for d in root.iterdir()),
            key=lambda d: d.name,
        )
        for module_dir in module_dirs:
            if not module_dir.is_dir() or module_dir.name.startswith("_"):
                continue

            # Skip if module folder is not installed
            if module_dir.name not in installed_folders:
                continue

            i18n_file = module_dir / "i18n" / f"{self.code}.json"
            if not i18n_file.exists():
                continue

            try:
                with open(i18n_file, "r", encoding="utf-8") as f:
                    # A plural entry is authored as an object of CLDR forms; flatten it to
                    # one key per category here, at the file boundary, so everything below
                    # — merge, the Translation rows, the dict served to the browser — stays
                    # a flat {source: value}.
                    catalogs[module_dir.name] = expand_plural_catalog(json.load(f))
            except (json.JSONDecodeError, IOError) as e:
                logger.error(f"Error loading translations from {module_dir.name}: {e}")
                continue

        new_records = []
        update_count = 0

        for source_text, (translated_value, module_name) in merge_catalogs(catalogs).items():
            existing = existing_map.get(source_text)

            if existing:
                if existing.value != translated_value:
                    await existing.update(value=translated_value)
                    update_count += 1
            else:
                new_records.append(
                    {
                        "language": self.id,
                        "key": source_text,
                        "source": source_text,
                        "value": translated_value,
                        "module": module_name,
                    }
                )

        # Bulk create new translations
        if new_records:
            await Translation.create(new_records)

        total_loaded = len(new_records) + update_count
        if total_loaded > 0:
            logger.info(f"Loaded {total_loaded} translations for {self.name}")

        await self._fill_shipped_record_translations()

    async def _fill_shipped_record_translations(self):
        """Copy shipped vocabulary into the records that hold it.

        A group called "Access Management", a unit of measure called "Dozen", a module
        category called "Sales" — the product ships those records, and their names are words
        we translate, not a customer's data. But they live in ROWS, and a record's
        translation is stored per record (see engine/field_translation.py), so enabling a
        language has to put the shipped translation where the reader will look for it.

        Doing it this way rather than resolving a record's value through the shared catalog
        at read time is the whole point: that lookup is keyed by English TEXT and cannot tell
        a caption from a value, which is how a user named "Admin" came back as the Arabic
        word for "Administration". Copied ONCE into the row, a translation belongs to that
        record and can never leak onto another.

        Only SEEDED records are touched — those carrying a module-managed `identifier` — and
        only entries that are absent, so a translation a user has edited is never overwritten
        and survives every upgrade.
        """
        from fullfinity.engine.field_translation import merged_blob

        env = env_ctx.get()
        Translation = get_model("Translation")
        catalog = {
            t.source: t.value
            for t in await Translation.filter(language=self.id).all()
            if t.source and t.value
        }
        if not catalog:
            return

        filled = 0
        for model_name, definition in (env.model_registry or {}).items():
            try:
                model = get_model(model_name)
            except ORMError:
                # The registry names a model whose class is not loaded in this database — a
                # Builder-defined model, or one left behind by an uninstalled module. This
                # is a best-effort sweep over what IS loaded, so one unresolvable entry must
                # not stop every other model's shipped translations from landing.
                continue
            translatable = getattr(model, "_translatable_fields", ())
            if not translatable or definition.get("_transient"):
                continue
            # Seeded records only. EVERY record gets an `identifier` — the ORM stamps an
            # auto one, `<ModelName>_<uuid4>`, on create — so "has an identifier" separates
            # nothing. What does is where it came from: a data file AUTHORS its identifier
            # (`core_multi_company`, `uom_dozen`), so an identifier that is not the
            # auto-generated shape is one somebody wrote in YAML, which is the definition of
            # shipped. Excluded in SQL rather than in Python so a large table is never
            # loaded to answer it.
            records = await model.filter(
                Q(identifier__isnotnull=True)
                & ~Q(identifier__startswith=f"{model_name}_")
            ).all()
            for record in records:
                updates = {}
                for field_name in translatable:
                    source = getattr(record, field_name, None)
                    if not isinstance(source, str) or not source:
                        continue
                    translated = catalog.get(source)
                    if not translated or translated == source:
                        continue
                    stored = (record.translations or {}).get(field_name, {})
                    if stored.get(self.code):
                        continue  # a human's translation wins, always
                    updates[field_name] = {self.code: translated}
                if updates:
                    await record.update(translations=merged_blob(record.translations, updates))
                    filled += 1

        if filled:
            logger.info(f"Filled shipped translations on {filled} record(s) for {self.name}")

    async def action_generate_translations(self):
        """Generate AI translations for this language."""
        from fullfinity.engine.translation import generate_translations_for_language

        if self.code == self.SOURCE_LANGUAGE:
            return {"message": "Cannot generate translations for source language"}

        if not self.active:
            self.active = True
            await self.save()

        count = await generate_translations_for_language(self.env, self.code)
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Generated {count} translation for {language}.",
                "Generated {count} translations for {language}.",
                count=count, language=self.name,
            ),
        }

    async def action_load_translations(self):
        """Re-read every installed module's `i18n/<code>.json` into this language.

        The answer to "the catalogs were regenerated, why is the app still in English?".
        Enabling a language loads them, so without this the only way to re-sync was to
        disable and re-enable — which reads as a destructive act for what is a refresh, and
        is not something anyone would guess.

        Runs over the whole selection, so a list can refresh every active language at once,
        and reports what happened rather than succeeding silently: at this scale "nothing
        visibly changed" and "it didn't run" look identical.
        """
        reloaded, skipped = [], []
        for language in self:
            if language.code == self.SOURCE_LANGUAGE:
                skipped.append(language.name or language.code)
                continue
            await language._load_translations()
            reloaded.append(language.name or language.code)

        if not reloaded:
            return {
                "type": "notify",
                "color": "blue",
                "message": t(
                    "{languages} is the source language — its text needs no translations.",
                    languages=summarize_list(skipped),
                ),
            }
        return {
            "type": "notify",
            "color": "green",
            "message": t(
                "Reloaded translations for {languages}.",
                languages=summarize_list(reloaded),
            ),
        }
