"""
v1.0: Upgrade company_scoped field values from CompanyConfig KV table to JSONB columns.
"""

from fullfinity.engine.context import env_ctx
import json
import logging

logger = logging.getLogger(__name__)


async def post_upgrade():
    """Move company_scoped data from CompanyConfig KV rows to JSONB columns on model tables."""
    env = env_ctx.get()
    conn = env.conn

    # Check if CompanyConfig table exists
    row = await conn.fetchrow(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'fk_company_config')"
    )
    if not row or not row["exists"]:
        return

    # Collect all stored company_scoped fields from model registry
    cs_fields = {}  # {model_name: {field_name: field_obj}}
    for model_name, model_cls in env.models.items():
        for field_name, field_obj in model_cls._company_scoped_fields.items():
            if field_obj.store:
                if model_name not in cs_fields:
                    cs_fields[model_name] = {}
                cs_fields[model_name][field_name] = field_obj

    if not cs_fields:
        return

    # Query CompanyConfig records matching ModelName.RecordID.FieldName pattern
    all_configs = await conn.fetch("SELECT id, key, value, company_id FROM fk_company_config WHERE key LIKE '%.%.%'")
    if not all_configs:
        return

    # Group by model -> record_id -> field_name -> {company_key: value}
    updates = {}
    config_ids_to_delete = []

    for config in all_configs:
        key = config["key"]
        parts = key.split(".", 2)
        if len(parts) != 3:
            continue

        model_name, record_id_str, field_name = parts
        try:
            record_id = int(record_id_str)
        except (ValueError, TypeError):
            continue

        if model_name not in cs_fields or field_name not in cs_fields[model_name]:
            continue

        company_id = config.get("company_id")
        company_key = str(company_id) if company_id else "false"

        raw_value = config["value"]
        try:
            value = json.loads(raw_value) if isinstance(raw_value, str) else raw_value
        except (json.JSONDecodeError, TypeError):
            value = raw_value

        updates.setdefault(model_name, {}).setdefault(record_id, {}).setdefault(field_name, {})[company_key] = value
        config_ids_to_delete.append(config["id"])

    # Batch UPDATE JSONB columns
    for model_name, records_data in updates.items():
        model_cls = env.models.get(model_name)
        if not model_cls:
            continue
        table_name = model_cls._table_name

        for record_id, fields_data in records_data.items():
            set_parts = []
            values = []
            param_idx = 1

            for field_name, company_values in fields_data.items():
                jsonb_val = json.dumps(company_values)
                set_parts.append(f'"{field_name}" = COALESCE("{field_name}", \'{{}}\'::jsonb) || ${param_idx}::jsonb')
                values.append(jsonb_val)
                param_idx += 1

            values.append(record_id)
            query = f'UPDATE "{table_name}" SET {", ".join(set_parts)} WHERE id = ${param_idx}'

            try:
                await conn.execute(query, *values)
            except Exception as e:
                logger.warning(f"Could not migrate CompanyConfig for {model_name}.{record_id}: {e}")

    # Delete migrated records
    if config_ids_to_delete:
        chunk_size = 500
        for i in range(0, len(config_ids_to_delete), chunk_size):
            chunk = config_ids_to_delete[i : i + chunk_size]
            placeholders = ", ".join(f"${j + 1}" for j in range(len(chunk)))
            await conn.execute(f"DELETE FROM fk_company_config WHERE id IN ({placeholders})", *chunk)

        logger.info(f"Migrated {len(config_ids_to_delete)} CompanyConfig records to JSONB columns")
