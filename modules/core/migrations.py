# SPDX-License-Identifier: Apache-2.0
"""Core data migrations — hooks referenced by `data` ledger entries (schema_changes.yaml).

These are pure data passes (not triggered by a schema change). They replace the retired
version-keyed `upgrades/vX_Y.py` mechanism: a `data` ledger entry runs once per DB via the
id clock, and each hook is written to be a no-op where it doesn't apply.
"""
import json
import logging

logger = logging.getLogger(__name__)


async def migrate_company_config_to_jsonb(env):
    """Move company_scoped values from the legacy CompanyConfig KV table to JSONB columns.

    Pre-1.0 storage kept company_scoped field values as `ModelName.RecordID.FieldName` rows
    in `fk_company_config`; 1.0 stores them in per-model JSONB columns. No-op on any DB that
    never had the legacy table (i.e. anything created at 1.0+).
    """
    conn = env.conn

    has_legacy = await conn.fetchrow(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'fk_company_config')"
    )
    if not has_legacy or not has_legacy["exists"]:
        return  # never had legacy storage — nothing to migrate

    # Collect stored company_scoped fields from the model registry.
    cs_fields = {}  # {model_name: {field_name: field_obj}}
    for model_name, model_cls in env.model_cache.items():
        for field_name, field_obj in model_cls._company_scoped_fields.items():
            if field_obj.store:
                cs_fields.setdefault(model_name, {})[field_name] = field_obj
    if not cs_fields:
        return

    all_configs = await conn.fetch(
        "SELECT id, key, value, company_id FROM fk_company_config WHERE key LIKE '%.%.%'"
    )
    if not all_configs:
        return

    updates = {}  # model -> record_id -> field -> {company_key: value}
    config_ids_to_delete = []
    for config in all_configs:
        parts = config["key"].split(".", 2)
        if len(parts) != 3:
            continue
        model_name, record_id_str, field_name = parts
        try:
            record_id = int(record_id_str)
        except (ValueError, TypeError):
            continue
        if model_name not in cs_fields or field_name not in cs_fields[model_name]:
            continue
        company_key = str(config["company_id"]) if config.get("company_id") else "false"
        raw = config["value"]
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            value = raw
        updates.setdefault(model_name, {}).setdefault(record_id, {}).setdefault(field_name, {})[company_key] = value
        config_ids_to_delete.append(config["id"])

    for model_name, records_data in updates.items():
        model_cls = env.model_cache.get(model_name)
        if not model_cls:
            continue
        table_name = model_cls._table_name
        for record_id, fields_data in records_data.items():
            set_parts, values, idx = [], [], 1
            for field_name, company_values in fields_data.items():
                set_parts.append(f'"{field_name}" = COALESCE("{field_name}", \'{{}}\'::jsonb) || ${idx}::jsonb')
                values.append(json.dumps(company_values))
                idx += 1
            values.append(record_id)
            try:
                await conn.execute(
                    f'UPDATE "{table_name}" SET {", ".join(set_parts)} WHERE id = ${idx}', *values
                )
            except Exception as e:
                logger.warning(f"Could not migrate CompanyConfig for {model_name}.{record_id}: {e}")

    if config_ids_to_delete:
        for i in range(0, len(config_ids_to_delete), 500):
            chunk = config_ids_to_delete[i:i + 500]
            placeholders = ", ".join(f"${j + 1}" for j in range(len(chunk)))
            await conn.execute(f"DELETE FROM fk_company_config WHERE id IN ({placeholders})", *chunk)
        logger.info(f"Migrated {len(config_ids_to_delete)} CompanyConfig records to JSONB columns")


async def migrate_followers_to_m2m(env):
    """Copy the legacy generic `followers` table (model, document, contact_id) into each
    model's per-model `followers` M2M junction.

    Followers used to live in one polymorphic table; they are now a navigable
    `ManyToMany("Contact")` injected on every _collaborate model, with a per-model
    junction (`fk<model>follower`). This carries existing rows across so no follower is
    lost on upgrade. No-op on a DB that never had the legacy table (created at/after the
    change), and idempotent (skips a link that already exists). The legacy table itself
    is dropped separately when the `Followers` model is retired.
    """
    conn = env.conn

    has_legacy = await conn.fetchrow(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'followers') AS e"
    )
    if not has_legacy or not has_legacy["e"]:
        return  # never had the legacy table — nothing to migrate

    rows = await conn.fetch(
        "SELECT model, document, contact_id FROM followers "
        "WHERE contact_id IS NOT NULL AND document IS NOT NULL AND model IS NOT NULL"
    )
    if not rows:
        return

    migrated = 0
    for r in rows:
        model_cls = env.model_cache.get(r["model"])
        if not model_cls:
            continue  # the followed model no longer exists
        field = model_cls._fields.get("followers")
        through_name = getattr(field, "through", None) if field else None
        through_cls = env.model_cache.get(through_name) if through_name else None
        if not through_cls:
            continue  # not a _collaborate model (no injected followers relation)

        host_fk, contact_fk = through_cls._through_fields  # (current side, related side)
        table = through_cls._table_name
        host_col, contact_col = f"{host_fk}_id", f"{contact_fk}_id"
        try:
            exists = await conn.fetchrow(
                f'SELECT 1 FROM "{table}" WHERE "{host_col}" = $1 AND "{contact_col}" = $2',
                r["document"], r["contact_id"],
            )
            if not exists:
                await conn.execute(
                    f'INSERT INTO "{table}" ("{host_col}", "{contact_col}") VALUES ($1, $2)',
                    r["document"], r["contact_id"],
                )
                migrated += 1
        except Exception as e:
            logger.warning(f"Could not migrate follower {r['model']}/{r['document']}: {e}")

    if migrated:
        logger.info(f"Migrated {migrated} followers from the legacy table into per-model M2M junctions")


async def unwrap_double_encoded_json(env):
    """Unwrap legacy double-encoded JSON columns to native JSONB.

    Pre-fix, `JSON.to_db_value` ran `json.dumps` *and* the driver's jsonb codec ran it
    again, so every `JSON` field was stored as a jsonb **string** (`"{}"`, `'"{\\"a\\": 1}"'`)
    instead of a native object/array — `jsonb_typeof` was always `'string'`. That
    round-tripped (it was decoded twice on read) but broke all jsonb operations
    (key/containment lookups, `isnull`-treats-empty). The write path now serializes once;
    this pass unwraps the one extra layer on existing rows so old and new storage agree.

    For each stored, non-company-scoped `JSON` column: `col #>> '{}'` extracts the jsonb
    string's text content (which is the original `json.dumps` output — always valid JSON),
    and re-casting `::jsonb` yields the native value. Guarded by `jsonb_typeof(col) =
    'string'` so it only touches the legacy shape and is idempotent (a second run is a
    no-op — native objects/arrays are already non-`'string'`). No-op on a fresh 1.0+ DB
    that never held double-encoded data.
    """
    conn = env.conn

    for model_name, model_cls in env.model_cache.items():
        if model_cls._transient:
            continue  # transient models are in-memory only (no table) — nothing to unwrap
        table = model_cls._table_name
        for field_name, field_obj in model_cls._fields.items():
            if type(field_obj).__name__ != "JSON":
                continue
            if not getattr(field_obj, "store", True):
                continue
            if getattr(field_obj, "company_scoped", False):
                continue  # company_scoped JSONB is a keyed map built directly, never double-encoded
            # A JSON string that is itself the text of a JSON object/array/keyword/number
            # is a double-encoded legacy value; unwrap one layer. A JSON string whose text
            # is not parseable JSON is a genuine native string — leave it. The CASE keeps
            # that distinction inside one idempotent statement.
            #
            # Run each column in its own SAVEPOINT: this pass runs inside the single atomic
            # `-u all` transaction, so a bare failure would abort that whole transaction and
            # every later statement would fail with "current transaction is aborted" — the
            # except below can't rescue a poisoned transaction. The savepoint scopes any
            # failure to this one column so the warning is meaningful and the upgrade survives.
            #
            # Use RAW SAVEPOINT SQL, not `async with conn.transaction()`: that upgrade
            # transaction is started manually (raw BEGIN), and asyncpg refuses
            # `Connection.transaction()` in a manually-started transaction ("cannot use
            # Connection.transaction() in a manually started transaction") — which would
            # make every column throw here and get skipped, silently no-op'ing the whole
            # unwrap on real upgrades (and under the test harness). Same pattern as
            # delete_model's drop guard in module.py.
            try:
                await conn.execute("SAVEPOINT unwrap_jde_col")
                await conn.execute(
                    f'''UPDATE {quote_ident(table)}
                        SET {quote_ident(field_name)} = ({quote_ident(field_name)} #>> '{{}}')::jsonb
                        WHERE jsonb_typeof({quote_ident(field_name)}) = 'string'
                          AND ({quote_ident(field_name)} #>> '{{}}') IS NOT NULL
                          AND (
                            ({quote_ident(field_name)} #>> '{{}}') ~ '^\\s*[\\[{{]'
                            OR ({quote_ident(field_name)} #>> '{{}}') IN ('null', 'true', 'false')
                            OR ({quote_ident(field_name)} #>> '{{}}') ~ '^-?[0-9]'
                          )'''
                )
                await conn.execute("RELEASE SAVEPOINT unwrap_jde_col")
            except Exception as e:
                await conn.execute("ROLLBACK TO SAVEPOINT unwrap_jde_col")
                await conn.execute("RELEASE SAVEPOINT unwrap_jde_col")
                logger.warning(f"Could not unwrap JSON column {model_name}.{field_name}: {e}")


def quote_ident(name: str) -> str:
    """Double-quote a SQL identifier (local helper — avoids importing engine internals)."""
    return '"' + name.replace('"', '""') + '"'


async def reconcile_contact_commercial_flags(env):
    """Make existing child contacts mirror their related company's customer/vendor flags.

    is_customer/is_vendor are now a property of the commercial entity (the top-level
    company): a contact with a related company reflects the company's flags rather than a
    per-contact value. Newly created/edited contacts are kept in sync by Contact.create/
    update, but rows that predate this change may hold stale independent values; this pass
    aligns them to their parent. Parentless contacts are untouched. Idempotent: only rows
    that differ from their parent are updated, so a repeat pass is a no-op.
    """
    conn = env.conn
    # Loop so a deeper tree (grandchildren) settles too; contacts are realistically only
    # two levels (company -> person), so this converges in one or two passes.
    for _ in range(10):
        result = await conn.execute(
            'UPDATE "contact" c '
            'SET is_customer = p.is_customer, is_vendor = p.is_vendor '
            'FROM "contact" p WHERE c.parent_id = p.id '
            'AND (c.is_customer IS DISTINCT FROM p.is_customer '
            'OR c.is_vendor IS DISTINCT FROM p.is_vendor)'
        )
        # asyncpg returns e.g. "UPDATE 0" when nothing changed — stop once settled.
        if result and result.rsplit(" ", 1)[-1] == "0":
            break


async def clear_stale_action_help_defaults(env):
    """Repurpose ``WindowAction.help_*`` from empty-state copy to action help (feedback #24).

    These three fields historically DEFAULTED to empty-state text ("No Records Found", "We
    could not find any records to display here.", icon "FileX2") and drove the "no records"
    view. They now feed a titlebar help popover and default to empty, so the popover only
    shows intentionally-authored help. Existing rows still carry the old factory defaults
    (re-import never resets omitted fields), so clear exactly those sentinel values here.
    Idempotent, and a no-op for any action that already has real help.
    """
    conn = env.conn
    await conn.execute(
        "UPDATE windowaction SET help_title = NULL WHERE help_title = $1",
        "No Records Found",
    )
    await conn.execute(
        "UPDATE windowaction SET help_message = NULL WHERE help_message = $1",
        "We could not find any records to display here.",
    )
    await conn.execute(
        "UPDATE windowaction SET help_icon = $1 WHERE help_icon = $2",
        "CircleHelp",
        "FileX2",
    )


async def backfill_user_contacts(env):
    """Give every User a linked Contact — even the System user.

    The System user is bootstrapped via raw SQL (to break the User↔Company FK
    cycle at DB-create), which bypasses User.create()'s auto-contact; older DBs
    may also hold other contactless users. Create a Person Contact for any user
    missing one and link it. Idempotent — a repeat pass finds nothing to do.
    """
    from fullfinity.engine.base import get_model

    User = get_model("User")
    Contact = get_model("Contact")
    for user in await User.filter().include_archived().all():
        if user.contact_id:
            continue
        contact = await Contact.create(
            name=user.name or user.email or "User",
            email=user.email,
            entity_type="Person",
            active=user.active,
        )
        await user.update(contact=contact[0].id)


async def narrow_default_user_template(env):
    """Drop administrative groups from the Default User Template on existing databases.

    The template shipped granting `core_admin` back when nothing consumed it. It now seeds
    the groups on the New User form, so leaving it as-is would prefill every newly created
    user with full administrator access. Re-point it at `core_internal` — day-to-day staff
    access — which is what a "default user" should start from.

    Only touches the template when it still carries admin, so an installation that has
    already tailored it keeps its own choice. Idempotent.
    """
    from fullfinity.engine.base import get_model

    User = get_model("User")
    Group = get_model("Group")

    template = await User.filter(identifier="core_default_user").include_archived().first()
    if not template:
        return

    await template.fetch_related("groups")
    current = {group.identifier for group in (template.groups or [])}
    if "core_admin" not in current:
        return  # already narrowed, or deliberately customised

    internal = await Group.filter(identifier="core_internal").first()
    if not internal:
        return

    await template.update(groups=[["set", [internal.id]]])


async def correct_seeded_uom_factors(env):
    """Fix the shipped metric UoMs, whose conversion factors were inverted.

    `factor` is how many BASE units one of this unit is worth — conversion to base
    multiplies by it (1 Dozen × 12 = 12 Units). Gram, Centimeter and Milliliter
    shipped with the reciprocal (1000, 100, 1000), so converting 500 g to the base
    Kilogram produced 500 000 kg instead of 0.5. Rewrite them to 0.001 / 0.01 /
    0.001, and give every shipped unit a rounding step matched to what it measures
    instead of the field's blanket 0.001 (three decimals on every quantity in the
    app, including whole "Unit" counts).

    Only rows still carrying the shipped-wrong value are touched, so an install that
    already corrected its own UoMs keeps its numbers. Idempotent.

    Quantities already recorded through a wrong factor cannot be recovered here —
    the conversion happened at write time — so a database that transacted in grams,
    centimeters or milliliters needs its stock for those products recounted.

    The 0.01 this gives `uom_unit` was itself too fine and is corrected to a whole 1 by
    `make_unit_uom_whole` below. Both are left in place: replayed in ledger order they
    land on the same value, and rewriting a hook that has already run somewhere would
    only split the two populations apart.
    """
    from fullfinity.engine.base import get_model

    UoM = get_model("UoM")

    # identifier -> (wrong factor to replace, correct factor, correct rounding)
    corrections = {
        "uom_kg": (None, None, 0.001),
        "uom_g": (1000.0, 0.001, 0.01),
        "uom_m": (None, None, 0.001),
        "uom_cm": (100.0, 0.01, 0.01),
        "uom_l": (None, None, 0.001),
        "uom_ml": (1000.0, 0.001, 0.01),
        "uom_unit": (None, None, 0.01),
        "uom_hour": (None, None, 0.01),
    }

    for identifier, (wrong_factor, right_factor, rounding) in corrections.items():
        uom = await UoM.filter(identifier=identifier).include_archived().first()
        if not uom:
            continue
        vals = {}
        if wrong_factor is not None and uom.factor == wrong_factor:
            vals["factor"] = right_factor
        # 0.001 was the field default every shipped unit fell back to — anything else
        # is a deliberate choice by the installation and is left alone.
        if uom.rounding == 0.001 and rounding != 0.001:
            vals["rounding"] = rounding
        if vals:
            await uom.update(**vals)


async def make_unit_uom_whole(env):
    """Give the shipped "Unit" a rounding step of a whole 1.

    A Unit is a count of discrete things: you cannot stock, pick, sell or plan 19.08 of
    them. It shipped at 0.01, so every quantity measured in Units — the default unit for
    every product — carried two meaningless decimals, and code that rounds to the step
    (supply planning, transfer reconciliation, the register) treated hundredths of an
    item as real.

    Only a Unit still sitting on that shipped 0.01 is rewritten; an installation that
    chose its own step keeps it. Idempotent.
    """
    from fullfinity.engine.base import get_model

    UoM = get_model("UoM")
    unit = await UoM.filter(identifier="uom_unit").include_archived().first()
    if unit and unit.rounding == 0.01:
        await unit.update(rounding=1.0)


async def shard_filestore_by_checksum(env):
    """Fan a database's flat filestore out into `ab/cd/` buckets.

    Files are content-addressed, and were written straight into
    `<FILESTORE_PATH>/<db_name>/`. One directory per tenant collects an entry for every
    distinct file ever uploaded, and on ext4 that has a hard ceiling: `dir_index` builds a
    two-level hash tree, and once it fills, creates fail with ENOSPC while df still reports
    free space. Well before that, every operation that enumerates the directory — backup,
    du, a recursive delete — degrades into a linear scan.

    Moving to two levels of 256 buckets keeps any single directory small permanently.
    Reads already fall back to the flat location (see `engine/filestore.existing_path`), so
    this is a pure storage reshape: nothing breaks whether it has run or not, and a
    filestore that is already sharded is left alone.
    """
    from fullfinity.engine.filestore import migrate_flat_to_sharded
    from fullfinity.engine.logging import logger

    try:
        moved = migrate_flat_to_sharded(env.db_name)
    except ValueError:
        return  # no FILESTORE_PATH configured — nothing to reshape
    if moved:
        logger.info(f"Filestore: moved {moved} file(s) into checksum buckets for '{env.db_name}'")


async def split_contact_type_into_kind_and_purpose(env):
    """`complex` hook for the retirement of Contact.type.

    A single five-member enum (Contact / Invoice Address / Delivery Address / Other
    Address / Private Address) was carrying three unrelated questions at once: what kind
    of row this is, what an address is used for, and whether it belongs in the customer's
    address book. That conflation is why an address that is both billed and shipped to
    needed two duplicate rows, and why "Other Address" had drifted into meaning "do not
    list this one again" at checkout.

    Split onto the axes that were always there:

      * ``entity_type`` gains ``Address`` — what the row IS (closed; code branches on it).
      * ``is_billing`` / ``is_shipping`` — what an address is USED FOR (independent, so
        one row can be both).
      * ``saved`` — whether it belongs in the reusable address book.

    ``Private Address`` had no consumers anywhere and carries no flags forward; a person's
    home address is HR-private data that belongs on Employee behind ``hr_manager``, not a
    row in the shared contact book where a dropdown could publish it.

    Then drop the column (a `complex` hook does its own DDL). Guarded + IF EXISTS, so this
    is a no-op on a fresh DB whose table was built without it.
    """
    conn = env.conn
    has = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'contact' AND column_name = 'type'"
    )
    if not has:
        return

    # Every address kind becomes an Address row; the purpose flags say which is which.
    # "Contact" rows keep whatever entity_type they already hold (Company or Person).
    await conn.execute(
        'UPDATE "contact" SET entity_type = \'Address\' '
        "WHERE \"type\" IN ('Invoice Address', 'Delivery Address', 'Other Address', 'Private Address')"
    )
    await conn.execute('UPDATE "contact" SET is_billing = TRUE WHERE "type" = \'Invoice Address\'')
    await conn.execute('UPDATE "contact" SET is_shipping = TRUE WHERE "type" = \'Delivery Address\'')
    # "Other Address" was checkout's stand-in for a one-off shipping address the customer
    # asked not to keep — a real row the order still points at, just not offered again.
    await conn.execute(
        'UPDATE "contact" SET is_shipping = TRUE, saved = FALSE WHERE "type" = \'Other Address\''
    )

    # An address is not a customer or a vendor. These flags are mirrored down from the
    # related company, which used to include address rows; clearing them keeps every
    # picker that selects on is_customer (the POS offline customer cache, for one) from
    # offering a loading dock as a customer.
    await conn.execute(
        'UPDATE "contact" SET is_customer = FALSE, is_vendor = FALSE '
        "WHERE entity_type = 'Address' AND (is_customer OR is_vendor)"
    )

    await conn.execute('ALTER TABLE "contact" DROP COLUMN IF EXISTS "type"')


async def strip_seeded_email_signoffs(env):
    """Remove the company-name sign-off from shipped email bodies that still carry it.

    How an email closes is resolved centrally at send time (`Message._resolve_signoff`):
    the sender's signature when they have one, the company name when they don't — once.
    The shipped bodies used to sign off with the company themselves, so a branded email
    named it four times (wrapper header, this line, the sender's signature, footer address
    block), and a sender WITH a signature saw both sign-offs stacked.

    Those bodies are seeded `apply_once: true` — deliberately, so a customer's edits to
    their own templates survive an upgrade — which also means removing the line from the
    shipped `.jinja` never reaches a database that already installed the module. This is
    the repair for those.

    It deletes only the exact offending element, never the rest of the body, so a template
    the customer has since rewritten around it keeps every one of their edits.
    """
    import re

    from fullfinity.engine.base import get_model

    EmailTemplate = get_model("EmailTemplate")

    # The seeded bodies that shipped a sign-off, and the `data-anchor` that identifies it.
    # `None` = the accounting follow-up, whose sign-off was a bare `{{ company.name }}` on
    # its own line with no wrapping element.
    seeded_signoffs = {
        "sale_order_send_template": "eso_signoff",
        "financial_document_send_template": "efd_signoff",
        "customer_statement_send_template": "ecs_signoff",
        "purchase_order_send_template": "epo_signoff",
        "ecommerce_order_confirmation": "eoc_signature",
        "ecommerce_abandoned_cart_recovery": "eac_signature",
        "followup_default_template": None,
    }

    repaired = 0
    for identifier, anchor in seeded_signoffs.items():
        template = await EmailTemplate.filter(identifier=identifier).first()
        if not template or not template.content:
            continue  # module not installed on this DB, or body already empty

        if anchor:
            # The whole <p …data-anchor="…">{{ company.name }}</p> element, and the blank
            # line it sat on. Anchored on BOTH the anchor and the company chain so a
            # paragraph the customer has repurposed under that anchor is left alone.
            pattern = (
                r'[ \t]*<p[^>]*data-anchor="' + re.escape(anchor) + r'"[^>]*>\s*'
                r"\{\{\s*company\.name\s*\}\}\s*</p>[ \t]*\r?\n?"
            )
        else:
            # A bare `{{ company.name }}` alone on its line.
            pattern = r"^[ \t]*\{\{\s*company\.name\s*\}\}[ \t]*\r?\n?"

        cleaned = re.sub(pattern, "", template.content, flags=re.MULTILINE)
        if cleaned == template.content:
            continue  # already clean, or the customer rewrote that part themselves

        await template.update(content=cleaned)
        repaired += 1

    if repaired:
        logger.info(
            "Removed the duplicate company sign-off from %s shipped email template(s); "
            "the send resolves one sign-off centrally",
            repaired,
        )


async def format_seeded_email_amounts(env):
    """Put the shipped email bodies back on the `money` filter.

    They printed a total as `{{ currency.symbol }} {{ "%.2f"|format(total) }}`, which is
    printf — it cannot group thousands, it hardcodes two decimals, and it always puts the
    symbol in front. So an order read `$ 31390.00` in the customer's inbox and `$31,390.00`
    on its own PDF; a 0-decimal currency (JPY) grew two, and a symbol-after currency was
    rendered symbol-first. `{{ total|money(currency) }}` takes all three from the currency
    record, the way every other surface does.

    The rewrite is surgical — only that exact fragment is replaced, anywhere in any body —
    so a template the customer has since edited keeps their edits and still gets the fix.
    """
    import re as _re

    from fullfinity.engine.base import get_model

    EmailTemplate = get_model("EmailTemplate")

    # `{{ currency.symbol }} {{ "%.2f"|format(<expr>) }}` — the shipped shape, tolerant of
    # whitespace and of a body that names a currency other than the record's own.
    pattern = _re.compile(
        r"\{\{\s*(?P<currency>[\w.]*currency)\.symbol\s*\}\}\s*"
        r"\{\{\s*[\"']%\.2f[\"']\s*\|\s*format\(\s*(?P<amount>[^)]+?)\s*\)\s*\}\}"
    )

    repaired = 0
    for template in await EmailTemplate.filter().all():
        if not template.content:
            continue
        rewritten = pattern.sub(
            lambda m: "{{ %s|money(%s) }}" % (m.group("amount"), m.group("currency")),
            template.content,
        )
        if rewritten == template.content:
            continue  # already on the filter, or this body never formatted an amount
        await template.update(content=rewritten)
        repaired += 1

    if repaired:
        logger.info(
            "Moved %s email template(s) onto the money filter, so amounts group thousands "
            "and take their decimals and symbol position from the currency",
            repaired,
        )


async def widen_translation_key(env):
    """`systranslation.key` from `varchar(255)` to `text`.

    The English source text is the translation key, and UI text has no length anyone gets
    to pick: 59 shipped strings are longer than 255 characters (longest 510). Enabling a
    language whose catalog held one failed the entire load — "Translation key: cannot be
    longer than 255 characters" — so those languages could not be switched on.

    Widening only, so no value can fail to convert and no data is at risk: every existing
    varchar(255) is a valid text. The plain `::text` cast is exact rather than lossy, and
    Postgres rewrites the column in one set-based statement inside the upgrade
    transaction. The index and the (language, key) unique constraint are preserved by
    ALTER TYPE; text entries index fine well past the longest key here.
    """
    from fullfinity.engine.migration_helpers import retype_column

    await retype_column(env, "Translation", "key", "text", using="key::text")


#: Every shipped language's endonym — its name written in that language. Keyed by code, and
#: the same values `data/languages.yaml` seeds, so a new database and an upgraded one agree.
LANGUAGE_NATIVE_NAMES = {
    "en": "English (US)", "en-GB": "English (UK)", "en-AU": "English (Australia)",
    "en-CA": "English (Canada)", "en-IN": "English (India)", "en-IE": "English (Ireland)",
    "en-NZ": "English (New Zealand)", "en-SG": "English (Singapore)",
    "ar": "العربية", "de": "Deutsch",
    "es-419": "Español (Latinoamérica)",
    "fr": "Français", "fr-CA": "Français (Canada)",
    "pt-BR": "Português (Brasil)", "pt-PT": "Português (Portugal)",
}

#: Language rows earlier releases seeded (by `identifier`, which for these equals the code)
#: and the product no longer ships. A FIXED historical list, not derived from what ships now:
#: a language dropped later gets its own ledger entry, and this one must keep meaning exactly
#: what it meant when it ran.
UNSHIPPED_SEEDED_LANGUAGES = (
    "cs", "da", "el", "es", "fi", "he", "hu", "id", "it", "ja", "ko", "ms", "nb", "nl",
    "pl", "ro", "ru", "sk", "sv", "th", "tr", "uk", "vi", "zh-CN", "zh-TW",
)


async def backfill_language_native_names(env):
    """Fill in each shipped language's endonym on databases that predate the field.

    The language picker is the one list somebody reads BEFORE the interface speaks their
    language, so listing the entries in English is circular — finding "Arabic" takes enough
    English to know that is what your language is called in it. `native_name` is what the
    picker shows, and the seed file carries it for new databases; `apply_once` records are
    never re-imported, so without this an existing install would keep an all-English picker
    forever.

    Only fills what is EMPTY, and only for codes we ship: a name somebody has edited is
    theirs, and a language they added themselves is not ours to name.
    """
    Language = env.model_cache.get("Language")
    if Language is None:
        return

    filled = 0
    for language in await Language.filter().include_archived().all():
        if (language.native_name or "").strip():
            continue
        native = LANGUAGE_NATIVE_NAMES.get(language.code)
        if not native:
            continue
        await language.update(native_name=native)
        filled += 1

    if filled:
        logger.info(
            "Filled the native name on %d language(s), so the picker names each one in "
            "the language it is offering",
            filled,
        )


async def remove_unshipped_languages(env):
    """Delete the seeded Language rows for the 25 languages the product stopped shipping.

    The shipped UI languages became English (with en-GB and its regional mirrors), Arabic,
    German, French (France and Canada), Portuguese (Portugal and Brazil) and Spanish (Latin
    America). The other seeded rows had no catalog behind them — switching one on loaded
    nothing and the screen stayed English — and `apply_once` rows are never revisited, so an
    existing database would list them forever after a new one stopped seeding them.

    Deleted, not archived: an inactive Language IS the "available to switch on" state, so
    archiving would leave them exactly where they were. Matched by the seeded `identifier`,
    so a language a customer created themselves (even with one of these codes) is never
    touched. Nothing is stranded: every reference to a Language — a user's, a contact's, a
    profile's, a website's default — is SET NULL, which reads as English everywhere, and its
    Translation rows go with it (CASCADE).
    """
    Language = env.model_cache.get("Language")
    if Language is None:
        return

    rows = (
        await Language.filter(identifier__in=list(UNSHIPPED_SEEDED_LANGUAGES))
        .include_archived()
        .all()
    )
    if not rows:
        return
    removed = len(rows)
    await Language.delete(rows)
    logger.info("Removed %d language(s) the product no longer ships", removed)


async def flag_addresses_under_commercial_contacts(env):
    """Carry `is_customer`/`is_vendor` down onto address rows that predate the change.

    The commercial flags mark a whole tree — a customer's people AND its addresses — so
    that one record cannot answer "is this a customer" two ways depending on which row is
    read. Only children created from now on get that for free; on an existing database
    every address sits at False, which is precisely the inconsistency the change exists to
    remove (a delivery address missing from a customer search that finds its own company).

    Walks parent → child so a nested tree (company → person → their site) settles in one
    pass, and touches only rows that actually differ.
    """
    Contact = env.model_cache.get("Contact")
    if Contact is None:
        return

    updated = 0
    frontier = await Contact.filter(parent__isnull=True).include_archived().all()
    seen = set()
    while frontier:
        children_of = {}
        for parent in frontier:
            if parent.id in seen:
                continue
            seen.add(parent.id)
            children_of[parent.id] = parent

        next_frontier = []
        for parent_id, parent in children_of.items():
            children = await Contact.filter(parent=parent_id).include_archived().all()
            stale = [
                c for c in children
                if c.is_customer != parent.is_customer or c.is_vendor != parent.is_vendor
            ]
            if stale:
                await Contact.update(
                    stale, is_customer=parent.is_customer, is_vendor=parent.is_vendor
                )
                updated += len(stale)
            # Re-read so the next level inherits what this level just settled on.
            next_frontier.extend(await Contact.filter(parent=parent_id).include_archived().all())
        frontier = next_frontier

    if updated:
        logger.info(
            "Carried the customer/vendor flags onto %d contact(s) under a commercial "
            "parent, so a customer's people and addresses are found with it",
            updated,
        )


# Every sequence the platform ships, and the exact prefix it shipped with before document
# numbers moved to a hyphen separator. Keyed by identifier and holding the OLD literal so
# the pass can tell "still on our default" from "the customer picked their own scheme" —
# only the former is ours to rewrite. Sequences whose module isn't installed simply aren't
# found. Kept here rather than split across fifteen modules because one convention changing
# once is one migration, not fifteen that have to agree with each other.
_SHIPPED_SLASH_PREFIXES = {
    # sales / purchase
    "sale_order_sequence": "SO/%(year)s/",
    "sale_return_sequence": "RMA/%(year)s/",
    "purchase_order_sequence": "PO/%(year)s/",
    "purchase_return_sequence": "PRET/%(year)s/",
    # inventory
    "package_sequence": "PKG/%(year)s/",
    "serial_number_sequence": "SN/",
    "lot_number_sequence": "LOT/",
    "landed_cost_sequence": "LC/%(year)s/",
    # invoicing — these shipped with no separator at all
    "customer_invoice_seq": "INV",
    "credit_note_seq": "CN",
    "vendor_bill_seq": "BILL",
    "debit_note_seq": "DN",
    "sales_journal_seq": "SJE",
    "purchase_journal_seq": "PJE",
    "cash_journal_seq": "CJE",
    "bank_journal_seq": "BJE",
    "misc_journal_seq": "MJE",
    # Seeded after the convention changed, so it already ships hyphenated and the pass
    # below leaves it alone. Listed anyway: the table is the record of every shipped
    # sequence, and a gap in it reads as one somebody forgot.
    "payment_seq": "PAY-",
    "scrap_order_sequence": "SCRAP-%(year)s-",
    "purchase_tender_sequence": "TEN-",
    "mrp_plm_eco_sequence": "ECO-",
    "mrp_aps_scenario_sequence": "APS-",
    # people
    "hr_employee_sequence": "EMP/",
    "hr_expense_sequence": "EXP/%(year)s/",
    "hr_advance_sequence": "ADV-%(year)s-",   # shipped hyphenated; nothing to move
    "hr_contract_sequence": "CON/%(year)s/",
    "hr_applicant_sequence": "APP/%(year)s/",
    # other apps
    "rental_order_sequence": "REN/%(year)s/",
    "repair_order_sequence": "REP/%(year)s/",
    "field_service_order_sequence": "FS/%(year)s/",
    "esignature_seq": "SIGN/",
    "subscription_seq": "SUB",
    "organization_seq": "ORG",
    "partner_agreement_sequence": "PA/%(year)s/",
}


def _hyphenated(prefix):
    """The shipped prefix rewritten in the hyphen convention.

    A slash becomes a hyphen; a prefix that carried no separator at all (the invoicing
    ones — `INV` produced `INV00042`) gains a trailing one.
    """
    if "/" in prefix:
        return prefix.replace("/", "-")
    if prefix.endswith("-"):
        return prefix  # already in the convention — a sequence seeded after the change
    return prefix + "-"


async def hyphenate_shipped_document_number_prefixes(env):
    """Move the shipped sequences off the slash separator: `SO/2026/00001` → `SO-2026-00001`.

    A document number does not stay inside the app — it lands in URLs, in generated PDF and
    export filenames, in e-invoicing payloads and in CSV columns, and a slash has to be
    escaped or stripped in every one of them (the sale-order report already sanitized it out
    of the filename it built). A hyphen survives all of them unchanged.

    The seeds are `apply_once` — a numbering scheme belongs to the customer, and a
    re-appliable seed would revert their prefix on every module update — so correcting the
    data files fixes only NEW databases. Existing ones are corrected here.

    Deliberately narrow, like its siblings in hr_expense/hr_contract/hr_recruitment: a row is
    rewritten only while it still looks EXACTLY like what we shipped. A customer who set
    their own prefix has adopted the numbering scheme and it is not ours to rewrite.

    Numbers already issued keep the value they were issued with. Renumbering a document
    someone has posted, printed or sent is never correct, and the two forms don't collide:
    `SO-2026-00043` cannot equal any `SO/2026/...` already on the books.
    """
    Sequence = env.model_cache.get("Sequence")
    if Sequence is None:
        return

    moved = 0
    for identifier, shipped_prefix in _SHIPPED_SLASH_PREFIXES.items():
        hyphenated = _hyphenated(shipped_prefix)
        if hyphenated == shipped_prefix:
            continue  # seeded after the change; nothing to move
        row = await Sequence.filter(identifier=identifier, prefix=shipped_prefix).first()
        if not row:
            continue
        await row.update(prefix=hyphenated)
        moved += 1

    if moved:
        logger.info(
            "Moved %d document-number sequence(s) onto the hyphen separator "
            "(SO/2026/00001 -> SO-2026-00001); numbers already issued are unchanged",
            moved,
        )


async def assign_missing_user_type(env):
    """Give every typeless account a User Type, so the category's requirement holds for the
    rows that predate it.

    "User Type" (Internal / Portal / Public) is now a mandatory category: the access picker
    offers no "No Access" for it and `User.check_mandatory_group_categories` refuses a user
    saved without one. Rows written before that could have none — a user created with an
    explicit empty group set (an API key's service account granted nothing, core's own demo
    colleagues, an admin who picked "No Access"). Such an account signs in and reaches
    nothing while still counting as a user, and it is invisible to every query that asks who
    the staff are.

    Internal is the answer for all of them: it is what the demo colleagues and any
    admin-created staff login were meant to have, and it is the only type an integration may
    hold (the key wizard refuses both external types). Nobody is moved between types — only
    accounts holding NO type at all are touched — and an admin can change one afterwards.

    Membership is read directly rather than through the implication graph because implied
    groups are materialised as real rows (`sync_implied_groups`), so a user whose type comes
    from Settings already has the Internal row.
    """
    Group = env.model_cache.get("Group")
    FkUserGroup = env.model_cache.get("FkUserGroup")
    User = env.model_cache.get("User")
    if Group is None or FkUserGroup is None or User is None:
        return

    required = await Group.filter(category_required=True).all()
    internal = next((g for g in required if g.identifier == "core_internal"), None)
    if not required or internal is None:
        return  # nothing declares a mandatory category (or core's own groups are absent)

    required_ids = [g.id for g in required]
    typed_ids = set(
        await FkUserGroup.filter(group__id__in=required_ids).values_list("user", flat=True).all()
    )
    all_ids = set(await User.filter().include_archived().values_list("id", flat=True).all())

    missing = sorted(all_ids - typed_ids)
    if not missing:
        return

    await FkUserGroup.create([{"user": user_id, "group": internal.id} for user_id in missing])
    logger.info(
        "Assigned the Internal user type to %d account(s) that held none — every user now "
        "answers the mandatory User Type category",
        len(missing),
    )


async def pin_filestore_id(env):
    """Write down the prefix this database's files are already under, so it stops being a name.

    A filestore key begins with one segment identifying the database that owns it. That segment
    used to BE the database's name, and a name is not an identity: restoring under a different
    one put every byte where the restored database would never look, renaming was impossible,
    and two databases called the same thing on different nodes of one bucket were one prefix —
    each serving the other's files.

    New databases mint an id (see `engine.filestore_identity`). This is the pass for the ones
    that already exist: their files ARE under their name, so the name is written down as the id
    rather than moving a single object. Nothing changes today; what changes is that the answer
    is now recorded instead of re-derived, so the next rename or restore cannot move it.

    A database created at or after the id — including one restored from an archive — already
    carries a row, and this leaves it alone.
    """
    from fullfinity.engine.filestore_identity import PARAM_NAME, write_owner

    conn = env.conn
    existing = await conn.fetchval("SELECT value FROM params WHERE name = $1", PARAM_NAME)
    if existing:
        return

    await conn.execute(
        "INSERT INTO params (name, value, created_date, updated_date) "
        "VALUES ($1, $2, now(), now())",
        PARAM_NAME,
        env.db_name,
    )
    # Stamped in the same pass, and correct by construction: this runs INSIDE the database it
    # is describing, so the live Postgres identity is that database's own. From here on a copy
    # made with Postgres rather than through this application is recognisable — it will carry
    # this stamp while running under a different database oid.
    await write_owner(conn)
    logger.info("Pinned filestore prefix for '%s' to its current name.", env.db_name)


async def backfill_core_user_params(env):
    """Write the three `default_*_user*_id` params on databases created while core's
    `post_install` hook was being silently skipped.

    Core's hook records which seeded account is the guest, which is the portal one, and which
    is the Default User Template — the template a brand-new user takes its groups from. An
    empty leftover `post_install.py` sitting beside `__init__.py` bound the SUBMODULE to that
    name on the package, shadowing the function; a module is not callable, so the runner
    passed straight over it without a word. Every database created in that window therefore
    has no template to resolve, which means a newly created user gets NO groups — and since
    "User Type" became a mandatory category, saving one now fails outright ("User Type is
    required"). Creating a database failed for the same reason, on its own admin account.

    Resolves each param from the record's stable identifier, exactly as the hook does, and
    only fills one in when it is absent — an installation that has re-pointed any of them
    keeps its own answer.
    """
    User = env.model_cache.get("User")
    Params = env.model_cache.get("Params")
    if User is None or Params is None:
        return

    wanted = {
        "default_guest_user_id": "core_guest_user",
        "default_portal_user_id": "core_portal_user",
        "default_user_template_id": "core_default_user",
    }

    written = []
    for param_name, identifier in wanted.items():
        if await Params.filter(name=param_name).first():
            continue
        user = await User.filter(identifier=identifier).include_archived().first()
        if not user:
            continue  # the seed itself is missing; a re-import of core's data is the fix
        await Params.create(name=param_name, value=str(user.id))
        written.append(param_name)

    if written:
        logger.info(
            "Recorded %d missing core user param(s) (%s) — new users can resolve their "
            "default groups again",
            len(written),
            ", ".join(written),
        )


async def contact_category_color_to_hex(env):
    """`complex` hook for ContactCategory.color: INTEGER palette index -> VARCHAR hex.

    A tag colour is a swatch from the tag palette; it was stored as the swatch's POSITION
    and is now its hex, so the tag's own form can edit it with `ColorInput` like every other
    colour field. The engine helper carries the index -> hex map and the type guard.
    """
    from fullfinity.engine.migration_helpers import retype_palette_index_to_hex

    await retype_palette_index_to_hex(env, "ContactCategory", "color")


async def work_schedule_timezone_to_selection(env):
    """`complex` hook for WorkSchedule.timezone: free-text Char -> the timezone Selection.

    The value was typed; it is now chosen from the same list `User.timezone` uses (IANA
    names, underscores shown as spaces). A typed IANA name is carried across as its choice;
    anything that is not a zone becomes UTC, which is what the attendance maths assumed for it anyway.
    """
    from fullfinity.engine.migration_helpers import narrow_to_selection
    from fullfinity.modules.core.timezones import TIMEZONE_CHOICES

    await narrow_to_selection(
        env, "WorkSchedule", "timezone", TIMEZONE_CHOICES,
        using="replace(timezone, '_', ' ')", fallback="UTC",
    )


async def keep_chosen_user_timezones(env):
    """Existing users who CHOSE a zone keep it; everyone else starts following their device.

    `User.timezone_auto` arrives with a constant default of True, so the additive migration
    turns it on for every existing user. Right for anyone still on the `UTC` default — that
    is almost certainly a zone nobody picked — but a user stored on any other zone set it
    deliberately, and their first sign-in from another device must not replace it.

    A user who genuinely chose UTC is indistinguishable from one who never looked; they are
    moved to their browser's zone once, and switching automatic off restores theirs.
    """
    User = env.model_cache.get("User")
    if User is None:
        return
    from fullfinity.engine.Q import Q

    chosen = await User.filter(~Q(timezone="UTC"), timezone_auto=True).include_archived().all()
    if chosen:
        await User.update(chosen, timezone_auto=False)
        logger.info("Kept the chosen time zone of %d user(s); automatic is off for them.", len(chosen))


async def normalize_phone_numbers(env):
    """Phone fields now store one form (E.164), so existing rows are rewritten into it.

    `phone=True` makes every new write and every filter canonical; rows written before it
    hold whatever was typed ("+1 (415) 555-0112", "0412 345 678"), which a comparison with
    the canonical form misses — the reason SMS opt-outs and inbound replies failed to
    match. The walk itself is the engine's (`fullfinity.engine.phone`), since it reads
    field declarations; a value that is not a dialable number is left as typed.
    """
    from fullfinity.engine.phone import normalize_stored_numbers

    result = await normalize_stored_numbers(env)
    if result["changed"] or result["kept"]:
        logger.info(
            "Phone numbers: stored %d in international form; left %d that are not dialable numbers as typed.",
            result["changed"],
            result["kept"],
        )


async def key_dashboard_layouts_by_view(env):
    """A saved dashboard layout is keyed by the dashboard view it was arranged on.

    The dashboard read its key from a value the server never sent, so every layout was
    saved under the one fallback key, "default_dashboard". Home has been the only dashboard
    shipped, so those layouts are Home's: they move to its view's identifier, which is what
    the dashboard now reads, and nobody's arrangement is lost.
    """
    Preference = env.model_cache.get("DashboardPreference")
    if Preference is None:
        return
    saved = await Preference.filter(dashboard_id="default_dashboard").all()
    if saved:
        await Preference.update(saved, dashboard_id="home_dashboard_view")
        logger.info("Moved %d saved dashboard layout(s) onto the Home dashboard.", len(saved))


async def drop_unique_duplicate_indexes(env):
    """A UNIQUE field no longer carries a second, plain index beside its constraint.

    A field declared `unique=True, index=True` got both: the constraint's own btree and an
    `idx_<table>_<field>`. Every model's base `identifier` is declared that way, so every
    table maintained a duplicate index on every insert and every non-HOT update — 25% of a
    200-row UPDATE, measured. The schema no longer creates it; this drops the ones that
    already exist. The constraint stays, so lookups by the field are as fast as before.
    """
    wanted = set()
    for model in env.model_registry.values():
        table = model.get("_table_name")
        if not table:
            continue
        for name, field in (model.get("fields") or {}).items():
            if field.get("unique") and field.get("index") and field.get("type") not in (
                "ManyToOne", "OneToOne", "ManyToMany", "OneToMany",
            ):
                wanted.add(f"idx_{table}_{name}")
    if not wanted:
        return
    present = [
        row["indexname"]
        for row in await env.conn.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
            "AND indexname = ANY($1::text[])",
            sorted(wanted),
        )
    ]
    for index_name in present:
        await env.conn.execute(f'DROP INDEX IF EXISTS "{index_name}"')
    if present:
        logger.info("Dropped %d index(es) that duplicated a unique constraint.", len(present))


async def move_notification_defaults_to_users(env):
    """A person's everywhere-default moved from a blank-keyed NotificationPreference row onto
    `User.notify_by`; the table now holds only per-record overrides.

    - A default row (no model, no record) becomes the user's `notify_by` — the newest one
      if several exist. "Never" is not offered as an everywhere-default (muting everything
      is how the one message that mattered gets missed), so it becomes "In App": the
      quietest default that still reaches them.
    - Per-model rows (a model but no record) are dropped: that tier had no way to be set
      and nothing reads it any more.
    - A per-record row that merely repeats the user's default is dropped, so changing the
      default later moves that record with it — the invariant `set_for_record` keeps.

    Runs after ledger entry 44, so "App" has already become "In App". Raw SQL because these
    rows are exactly the ones the model now refuses to hold.
    """
    conn = env.conn
    exists = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'notificationpreference')"
    )
    if not exists:
        return
    await conn.execute(
        """
        UPDATE sysuser u
           SET notify_by = CASE WHEN d.preference = 'Email' THEN 'Email' ELSE 'In App' END
          FROM (
                SELECT DISTINCT ON (user_id) user_id, preference
                  FROM notificationpreference
                 WHERE model IS NULL AND document IS NULL
                 ORDER BY user_id, created_date DESC NULLS LAST, id DESC
               ) d
         WHERE u.id = d.user_id
        """
    )
    await conn.execute(
        "DELETE FROM notificationpreference WHERE model IS NULL OR model = '' OR document IS NULL"
    )
    await conn.execute(
        """
        DELETE FROM notificationpreference p
         USING sysuser u
         WHERE p.user_id = u.id AND p.preference = u.notify_by
        """
    )


async def euro_for_croatia_and_bulgaria(env):
    """Croatia (2023) and Bulgaria (2026) use the euro; databases created before the
    Eurozone list knew that seeded them with the kuna and the lev. Moves each to EUR, but
    only while it still holds that retired currency (or none) — a deliberate choice stands.
    """
    await env.conn.execute(
        """
        UPDATE country c
           SET currency_id = eur.id
          FROM currency eur
         WHERE eur.name = 'EUR'
           AND c.code IN ('HRV', 'BGR')
           AND (c.currency_id IS NULL
                OR c.currency_id IN (SELECT id FROM currency WHERE name IN ('HRK', 'BGN')))
        """
    )


async def message_branding_flag_to_email_layout(env):
    """`Message.use_company_branding` (a Boolean every caller set) became `email_layout`.

    The additive migration has already added `email_layout` at its default, "Branded" — right
    for every row that was branded. The rows that were NOT are campaign sends, whose body is
    its own design; they become "Custom Design" so a retried or rescheduled one is not suddenly
    wrapped. Runs before the ledger entries that drop the old columns, and is a no-op on a
    database that never had them.
    """
    conn = env.conn
    has_flag = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
             WHERE table_name = 'message' AND column_name = 'use_company_branding'
        )
        """
    )
    if not has_flag:
        return
    await conn.execute(
        "UPDATE message SET email_layout = 'Custom Design' WHERE use_company_branding IS FALSE"
    )


async def email_route_target_model_to_registry(env):
    """`complex` hook for EmailRoute.target_model: a typed class name -> a ModelRegistry record.

    The model a route creates records in was typed into the form ("HelpdeskTicket"), and the
    Email Routes list showed that identifier. It is now picked from the model registry, so the
    list shows the model's label and a misspelling is not possible. A Char and a relation do not
    share a column (`target_model` vs `target_model_id`): the additive pass has already added
    the new one, so each row's name is looked up in the registry, then the old column dropped.

    A name with no registry row named a model that is not loaded in this database — such a
    route could never create anything (inbound mail to it was logged and dropped), so it is
    deleted, with a log line naming its address. Guarded on the old column, so a fresh database
    and a second run are no-ops.
    """
    from fullfinity.engine.db import invalidate_statement_cache, quote_identifier
    from fullfinity.engine.migration_helpers import remap_column

    conn = env.conn
    route_table = env.model_registry["EmailRoute"]["_table_name"]
    registry_table = env.model_registry["ModelRegistry"]["_table_name"]
    has_old = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns WHERE table_name = $1 AND column_name = 'target_model'",
        route_table,
    )
    if not has_old:
        return

    route_q = quote_identifier(route_table)
    registry_q = quote_identifier(registry_table)
    await remap_column(
        env, "EmailRoute", "target_model_id",
        using=(
            f"SELECT mr.id FROM {registry_q} mr WHERE mr.name = {route_q}.target_model "
            f"ORDER BY mr.id LIMIT 1"
        ),
        where="target_model_id IS NULL",
    )
    stranded = await conn.fetch(
        f"DELETE FROM {route_q} WHERE target_model_id IS NULL RETURNING address, target_model"
    )
    for row in stranded:
        logger.warning(
            "Deleted email route '%s': it created records in '%s', which is not a model in this "
            "database, so it could never route an email.",
            row["address"], row["target_model"],
        )
    await conn.execute(f"ALTER TABLE {route_q} DROP COLUMN IF EXISTS target_model")
    await invalidate_statement_cache(conn)


async def give_countries_identifiers(env):
    """Give every generated country its seed-data handle (`country_fr`).

    Countries are generated from ISO 3166 when a database is created, and used to be
    generated without an identifier — so no data file could name one, and a localization
    pack could not ship anything keyed to its own country (its invoicing regime). New
    databases get the identifier at generation (`Country.identifier_for`); this gives it to
    the countries of an existing one.

    The countries of an existing database are not blank: `create` stamps every record it
    writes without an identifier with a random `Country_<uuid>`, so that stamp is what
    "has no handle yet" looks like and is replaced (nothing can reference a random value).
    An identifier anyone CHOSE is left alone, as are a country whose code is not an ISO
    country and a handle some other country already holds. Matched by the stored alpha-3
    `code`. Idempotent.
    """
    from fullfinity.engine.base import get_model

    Country = get_model("Country")
    countries = await Country.filter().include_archived().all()

    def unnamed(country):
        return not country.identifier or country.identifier.startswith("Country_")

    taken = {c.identifier for c in countries if not unnamed(c)}
    for country in (c for c in countries if unnamed(c)):
        alpha_2 = country.iso_alpha_2()
        if not alpha_2:
            continue
        identifier = Country.identifier_for(alpha_2)
        if identifier in taken:
            continue
        await country.update(identifier=identifier)
        taken.add(identifier)


def _mirror_sql_plan(model_cache):
    """([(table, column, joins, source, label)], [unplanned labels]) — every stored
    `related_field` mirror whose whole path is stored columns: each hop a stored
    ManyToOne/OneToOne, the last field a column of its own (a value, a key, or another
    stored mirror). `joins` is the LEFT JOIN chain from the mirror's table (aliased `m0`),
    `source` the expression it copies.

    A mirror whose path passes through something that is not one stored column (a value
    computed on read, a company-scoped or translated value) has no single stored answer to
    compare against, and is listed instead."""
    from fullfinity.engine.fields import ManyToMany, ManyToOne, OneToMany, OneToOne

    def columnless(f):
        return (f is None or f.company_scoped or f.translate
                or isinstance(f, (OneToMany, ManyToMany)) or not f.store)

    plans, unplanned, seen = [], [], set()
    for model_name, model in model_cache.items():
        table = model._table_name
        if not table or model._transient:
            continue
        for name, field in model._fields.items():
            if (not field.related_field or field.calculate or not field.store
                    or isinstance(field, (OneToMany, ManyToMany)) or field.company_scoped):
                continue
            if (table, name) in seen:
                continue  # the same table reached again through an __inherit__ alias
            seen.add((table, name))
            hops = field.related_field.split("__")
            current, alias, joins, source = model, "m0", [], None
            for i, hop in enumerate(hops):
                hop_field = current._fields.get(hop)
                if columnless(hop_field):
                    break
                relational = isinstance(hop_field, (ManyToOne, OneToOne))
                column = f"{hop}_id" if relational else hop
                if i == len(hops) - 1:
                    source = f'{alias}."{column}"'
                    break
                target = model_cache.get(hop_field.related_model) if relational else None
                if target is None or not target._table_name:
                    break
                nxt = f"m{i + 1}"
                joins.append(f'LEFT JOIN "{target._table_name}" {nxt} ON {nxt}.id = {alias}."{column}"')
                current, alias = target, nxt
            if source is None:
                unplanned.append(f"{model_name}.{name}")
                continue
            own = f"{name}_id" if isinstance(field, (ManyToOne, OneToOne)) else name
            plans.append((table, own, joins, source, f"{model_name}.{name}"))
    return plans, unplanned


async def refresh_stored_mirrors(env):
    """Re-derive every stored `related_field` mirror from the record it mirrors.

    A stored mirror (`JournalEntryLine.entry_state`, `related_field="entry__state"`) is a
    column the engine keeps equal to its path. For a time it did not: a parent's change
    refreshed the mirror on its LAST child only (`_flush_deferred_cascades` refreshed outside
    its loop), so a posted journal entry kept "Draft" on every line but one — and everything
    that reads the mirror (the books check, open items, a statement's filter, a pivot) saw
    half an entry. The engine was fixed; the rows it had already written were not, and
    nothing rewrites a mirror until its parent changes again, which for a posted entry is
    never. A database traded on such a release upgraded with its books visibly unbalanced.

    So, once per database: every mirror whose path is stored columns is compared with its
    source in SQL and corrected where the source HAS a value and the mirror holds another —
    repeated while anything changes, since a mirror may read another mirror. Where the path
    ends empty the mirror is left alone: that is a value the creating code supplied because
    there was nothing to copy (a cost layer at a customer location, which belongs to no
    warehouse, carries its company from the move that made it), which `create` deliberately
    keeps and the bug never touched. Only differing rows are written; a database whose
    mirrors were always right changes nothing. Raw SQL by design: the rows are wrong in the
    database, and the ORM would hand the stale column back as the answer.
    """
    conn = env.conn
    plans, unplanned = _mirror_sql_plan(env.model_cache)
    existing = {
        (r["table_name"], r["column_name"])
        for r in await conn.fetch(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'")
    }
    total = {}
    for _round in range(6):
        changed = 0
        for table, column, joins, source, label in plans:
            if (table, column) not in existing:
                continue  # not created on this database
            status = await conn.execute(
                f'UPDATE "{table}" AS t SET "{column}" = sub.v '
                f'FROM (SELECT m0.id, {source} AS v FROM "{table}" m0 {" ".join(joins)}) sub '
                f'WHERE t.id = sub.id AND sub.v IS NOT NULL AND t."{column}" IS DISTINCT FROM sub.v'
            )
            count = int(status.rsplit(" ", 1)[-1])
            if count:
                total[label] = total.get(label, 0) + count
                changed += count
        if not changed:
            break
    for label, count in sorted(total.items()):
        logger.info("Stored mirror %s: corrected %s stale row(s)", label, count)
    if unplanned:
        logger.info("Stored mirrors read through a value with no column of its own, left as "
                    "they are: %s", ", ".join(sorted(unplanned)))
    return total


async def stamp_live_database(env):
    """Give an existing database the stamp that says it is the live one.

    A database records the Postgres identity it was declared live under, and a copy — which
    always lands on a new oid — is not live: it sends no email, runs no scheduled job and
    charges nothing until someone adopts it (`engine.environment`). Databases created before the
    stamp have none, and are treated as live in the meantime.

    Every one of them is stamped LIVE, unconditionally, because that is what each of them is
    today and changing it in an upgrade would be an outage. Deciding by filestore ownership was
    considered and rejected: a database moved between servers with `pg_dump` and never adopted
    fails that check while being someone's production — treating it as a copy would silently stop its
    email and jobs. A copy made from here on is recognised by the stamp.
    """
    from fullfinity.engine.environment import LIVE_PARAM, mark_live

    conn = env.conn
    if await conn.fetchval("SELECT value FROM params WHERE name = $1", LIVE_PARAM) is not None:
        return
    await mark_live(conn)
    logger.info("Stamped '%s' as the live database.", env.db_name)


async def withhold_demo_mail_backlog(env):
    """Settle the demo mail an earlier install left QUEUED, on a demo database.

    Loading demo data runs the real lifecycle, so it queued real email — Sign's signature
    requests, helpdesk replies, campaign sends, subscription dunning — to the demo contacts
    (real domains) and to the System user's bare `system` address. Any server with a real mail
    key that ran such a database's jobs delivered that backlog — near a thousand a day from
    development databases at its peak — and a demo golden hands it to every copy made of it.
    Module installs and updates now withhold what they queue on a demo database
    (`Module._withhold_demo_mail`); this settles what was queued before that.

    Selected by WHO it is addressed to, not by when: only a message whose every recipient is a
    demo contact (a record authored by a `demo/` file, identifier `demo_…`) or the System user.
    A live database installed with demo data keeps any real mail it has waiting.
    """
    from fullfinity.engine.base import Q, get_model, t
    from fullfinity.engine.middleware import get_param

    if await get_param("demo") != "true":
        return
    contacts = await get_model("Contact").filter(identifier__startswith="demo_").include_archived().all()
    demo_addresses = {c.email.strip().lower() for c in contacts if c.email}
    system = await get_model("User").filter(identifier="core_system_user").include_archived().first()
    if system and system.email:
        demo_addresses.add(system.email.strip().lower())

    pending = await get_model("Message").filter(
        Q(direction="Outbound", delivery_channel="Email")
        & (Q(send_state__in=["Queued", "Sending"])
           | (Q(send_state="Failed") & Q(next_retry_at__neq=None)))
    ).all()
    settled = 0
    for message in pending:
        try:
            recipients = json.loads(message.recipients or "[]")
        except (ValueError, TypeError):
            continue
        if not isinstance(recipients, list):
            continue
        addresses = {str(r).strip().lower() for r in recipients}
        if addresses and addresses <= demo_addresses:
            await message._withhold(t("Demo data: never sent."))
            settled += 1
    if settled:
        logger.info("Withheld %s queued demo email(s) in '%s'.", settled, env.db_name)  # i18n: diagnostic


async def normalize_web_addresses(env):
    """Web-address fields (`Char(url=True)`) now store their scheme, so existing rows get it.

    A website saved as `acme.com` before the role existed would draw as a link that opens
    nothing. The walk is the engine's (`fields.normalize_stored_urls`), since it reads field
    declarations; text that does not read as an address is left as typed.
    """
    from fullfinity.engine.fields import normalize_stored_urls

    result = await normalize_stored_urls(env)
    if result["changed"]:
        logger.info("Web addresses: gave %d stored address(es) their https:// scheme.", result["changed"])  # i18n: diagnostic


async def give_companies_their_timezone(env):
    """Companies gained a time zone (what "today" is for their documents). An existing company
    takes the zone most of its own users work in — the users whose default company it is — else
    UTC. Only a company with none set is touched, so a replay never overrides a choice."""
    from collections import Counter

    from fullfinity.engine.base import elevate, get_model

    with elevate():
        Company, User = get_model("Company"), get_model("User")
        for company in await Company.filter().include_archived().all():
            if company.timezone:
                continue
            zones = Counter(u.timezone for u in await User.filter(default_company=company.id).all()
                            if u.timezone)
            await company.update(timezone=zones.most_common(1)[0][0] if zones else "UTC")


async def key_direct_messages_and_own_channels(env):
    """Chat channels gained an owner and Direct channels a pair key (`Channel.dm_key`).

    Every channel without an owner takes the person who created it. Every Direct channel
    between two distinct people — or a person's own notes — gets its pair key; when racing
    creators once left a pair with two DMs, the oldest keeps the key and the younger one stays
    readable but is no longer the pair's DM (a new message goes to the oldest)."""
    from collections import defaultdict

    from fullfinity.engine.base import elevate, get_model

    with elevate():
        Channel, Member = get_model("Channel"), get_model("ChannelMember")
        for channel in await Channel.filter(owner__isnull=True, created_by__isnull=False).all():
            await channel.update(owner=channel.created_by_id)

        dms = await Channel.filter(kind="Direct", dm_key__isnull=True).order_by("id ASC").all()
        if not dms:
            return
        members = defaultdict(set)
        for row in await Member.filter(channel__in=[c.id for c in dms]).all():
            members[row.channel_id].add(row.user_id)
        taken = set(
            await Channel.filter(kind="Direct", dm_key__isnull=False).values_list("dm_key", flat=True).all()
        )
        keyed = 0
        for channel in dms:
            people = sorted(members.get(channel.id, ()))
            if not people or len(people) > 2:
                continue
            key = f"{people[0]}:{people[-1]}"
            if key in taken:
                continue
            taken.add(key)
            await channel.update(dm_key=key)
            keyed += 1
        if keyed:
            logger.info("Chat: keyed %d direct message channel(s) by their pair.", keyed)  # i18n: diagnostic


async def record_module_licenses(env):
    """`Module.license` arrived empty on every existing database.

    The module-list scan writes it from each manifest, but on the upgrade that adds the column
    the scan runs before the column exists, so the write is narrowed away and the migration
    backfills the default (""). This fills each blank one the way the scan would have: the
    manifest's own `license:`, else the licence the scope table gives the module's directory.
    Later scans keep it current; a module whose files are gone is left blank."""
    import os

    import yaml

    from fullfinity.engine.base import elevate, get_model
    from fullfinity.engine.license_gate import scope_license

    with elevate():
        Module = get_model("Module")
        for module in await Module.filter(license="").all():
            declared = None
            manifest_path = os.path.join(module.path or "", "manifest.yaml")
            if module.path and os.path.isfile(manifest_path):
                with open(manifest_path) as fh:
                    declared = (yaml.safe_load(fh) or {}).get("license")
            value = declared or (scope_license(module.path) if module.path else None)
            if value:
                await module.update(license=value)


async def mention_tokens_become_chips(env):
    """A mention used to be stored as a bare `@[12]` token, and nothing turned it back into a
    name — a note read "@[12] can you check this?" on the record, and the token went out in
    emails. A mention is now the chip the editors draw (`@Name`, carrying the user id), so the
    tokens already stored are rewritten into chips. Only `@[digits]` is touched; a user that no
    longer exists keeps their number as the chip's text."""
    import re

    from fullfinity.engine.base import elevate, get_model
    from fullfinity.modules.core.mentions import mention_chip

    token = re.compile(r"@\[(\d+)\]")
    with elevate():
        Message = get_model("Message")
        rows = await Message.filter(content__contains="@[").include_archived().all()
        chips = {}
        changed = 0
        for msg in rows:
            ids = {int(m) for m in token.findall(msg.content or "")}
            if not ids:
                continue
            for uid in ids - chips.keys():
                chips[uid] = await mention_chip(uid)
            content = token.sub(lambda m: chips[int(m.group(1))], msg.content)
            # Elevated, so the authorship guard does not apply: these are the same words in their
            # stored form, not anyone rewriting what was said. (A change-log entry never holds a
            # mention, so its own guard is never in the way.)
            await msg.update(content=content)
            changed += 1
        if changed:
            logger.info("Mentions: rewrote %d message(s) from @[id] tokens to name chips.", changed)  # i18n: diagnostic


async def make_company_logos_public(env):
    """`data` id=80: a company's Logo becomes a public file.

    A website with no logo of its own draws its company's in the header, so the company logo
    is shown to anonymous visitors — and stored private, it was refused to any of them who had
    no session (a crawler, a link preview, a first visit landing on the 404 page). The field
    is public now, so new uploads are; this makes the ones already uploaded public too.
    Idempotent, and a no-op on a fresh database.
    """
    await env.conn.execute(
        """
        UPDATE attachment
           SET is_public = true
         WHERE NOT is_public
           AND id::text IN (SELECT image::text FROM company WHERE image IS NOT NULL)
        """
    )


async def refine_coarse_unit_roundings(env):
    """`data` id=81: a unit too coarse to hold one base unit gets a rounding that can.

    The unit form now refuses a rounding coarser than `base.rounding / factor` (see
    `UoM._check_precision`); a database that saved one before then still converts through
    it, silently — Dozens at whole dozens turned a 22-unit pick into 2 Dozens and dropped a
    2-unit shortfall as 0 Dozens. Each such unit is set to the largest power of ten within
    its bound, `max(base rounding, 1) / factor` (Dozens: 0.01). Idempotent, and a no-op
    where every unit is already fine.
    """
    rows = await env.conn.fetch(
        """
        UPDATE uom AS u
           SET rounding = power(10, floor(log(greatest(b.rounding, 1) / u.factor)))
          FROM uom AS b
         WHERE b.category_id = u.category_id
           AND b.is_base_uom
           AND NOT u.is_base_uom
           AND u.factor > 0
           AND b.rounding > 0
           AND u.rounding > (greatest(b.rounding, 1) / u.factor) * (1 + 1e-9)
        RETURNING u.name, u.rounding
        """
    )
    for row in rows:
        logger.info("Unit %s rounding refined to %s to hold one base unit", row["name"], row["rounding"])
