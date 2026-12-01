# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Data carried by this module's `complex` ledger entries (schema_changes.yaml)."""


async def carry_entity_contact_to_company(env):
    """Carry each group member's Intercompany Contact onto its company.

    The contact that stands for an entity in the other members' books used to be set on
    the member row, once per group. It is a fact about the company, so it now lives on
    Company.intercompany_contact. A company that already has one keeps it; otherwise it
    takes the contact of its first member row (by sequence) that names one. Runs BEFORE
    the old column is dropped (the ledger entry naming this hook drops it).
    """
    entity = env.model_registry.get("ConsolidationEntity")
    company = env.model_registry.get("Company")
    if entity is None or company is None:
        return
    from fullfinity.engine.db import quote_identifier

    entity_table = entity["_table_name"]
    company_table = company["_table_name"]
    has_column = await env.conn.fetchrow(
        "SELECT 1 FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
        entity_table, "contact_id",
    )
    if not has_column:
        return  # already carried, or a database that never had the column
    await env.conn.execute(
        f"""
        UPDATE {quote_identifier(company_table)} AS c
           SET intercompany_contact_id = picked.contact_id
          FROM (
                -- One contact per company, and one company per contact: a contact stands
                -- for one company only (Company.validate_intercompany_contact).
                SELECT DISTINCT ON (contact_id) company_id, contact_id
                  FROM (
                        SELECT DISTINCT ON (company_id) company_id, contact_id
                          FROM {quote_identifier(entity_table)}
                         WHERE contact_id IS NOT NULL
                         ORDER BY company_id, sequence, id
                       ) AS per_company
                 ORDER BY contact_id, company_id
               ) AS picked
         WHERE c.id = picked.company_id
           AND c.intercompany_contact_id IS NULL
           AND NOT EXISTS (
                SELECT 1 FROM {quote_identifier(company_table)} AS other
                 WHERE other.intercompany_contact_id = picked.contact_id
           )
        """
    )
