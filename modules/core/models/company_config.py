# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.models import elevate
import json


class CompanyConfig(Model):
    """
    Persistent key-value storage for company-scoped configuration.

    - company=NULL means global default
    - company=<id> means company-specific override

    Lookup order: company-specific first, then global fallback.
    """

    _verbose_name = "Company Configuration"
    _name_field = "key"

    key = Char(max_length=255, index=True, required=True, description="Key")
    value = Text(description="Value (JSON)")
    company = ManyToOne(
        "Company",
        related_name="config_values",
        on_delete="CASCADE",
        description="Company",
        index=True,
    )

    async def get_value(cls, key: str, company_id: int = None, default=None):
        """
        Get a configuration value.

        Lookup order:
        1. Company-specific value (if company_id provided)
        2. Global value (company=NULL)
        3. Default value

        Values are cached per-request to avoid repeated database queries.
        """
        # Use request-level cache to avoid repeated DB queries
        env = env_ctx.get()
        cache_key = (key, company_id)

        # Initialize cache on env if not present
        if not hasattr(env, "_company_config_cache"):
            env._company_config_cache = {}

        # Check cache first
        if cache_key in env._company_config_cache:
            cached = env._company_config_cache[cache_key]
            return cached if cached is not None else default

        # Not in cache - fetch from DB (elevated - internal system operation)
        #
        # The company-specific read runs under `as_company(company_id)`. `elevate()`
        # lifts ACLs and record rules but NOT the multi-company read filter, and callers
        # routinely ask about a company the reader hasn't selected in the switcher (a cron
        # over every company, an install hook, a record resolving its own company). Without
        # narrowing the selection that read returns nothing and the lookup silently falls
        # through to the global row or `default` — reporting a wrong value rather than the
        # company's real one.
        value = None
        with elevate():
            if company_id:
                # Try company-specific first
                with as_company(company_id):
                    record = await cls.filter(key=key, company__id__eq=company_id).first()
                if record:
                    value = cls._deserialize(record.value)

            # Fall back to global if no company-specific value
            if value is None:
                record = await cls.filter(key=key, company__isnull=True).first()
                if record:
                    value = cls._deserialize(record.value)

        # Cache the result (even if None, to avoid re-querying)
        env._company_config_cache[cache_key] = value

        return value if value is not None else default

    async def set_value(cls, key: str, value, company_id: int = None):
        """
        Set a configuration value.

        If company_id is provided, sets company-specific value.
        If company_id is None, sets global value.
        """
        serialized = cls._serialize(value)

        # Elevated - internal system operation.
        #
        # `company_scope` matters MORE on the write path than the read path: the "does a row
        # already exist?" lookup is company-filtered while the create below is not, so for a
        # company outside the reader's selection this found nothing and inserted a SECOND
        # row for the same (key, company) — after which get_value's `.first()` returns
        # whichever row the planner happens to hand back.
        with elevate():
            if company_id:
                with as_company(company_id):
                    record = await cls.filter(key=key, company__id__eq=company_id).first()
            else:
                record = await cls.filter(key=key, company__isnull=True).first()

            if record:
                record.value = serialized
                await record.save()
            else:
                # Use 'company' field name (not company_id) for create
                create_data = {
                    "key": key,
                    "value": serialized,
                }
                if company_id:
                    create_data["company"] = company_id  # ORM handles int -> related instance
                await cls.create(**create_data)

        _forget_cached(key, company_id)
        # A setting can gate what a screen shows (`visible_setting` on a menu, a field or a
        # settings row is resolved per request against these values), so the browsers must
        # stop reusing the payloads they cached under the previous configuration.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()


    async def delete_value(cls, key: str, company_id: int = None):
        """
        Delete a configuration value.

        If company_id is provided, deletes company-specific value.
        If company_id is None, deletes global value.

        Used for cleaning up orphaned references when M2O/M2M records are deleted.
        """
        # Elevated - internal system operation. Scoped for the same reason as set_value:
        # the DELETE's WHERE clause carries the company filter, so an unscoped delete for a
        # company outside the reader's selection matches nothing and silently leaves the
        # orphaned row behind.
        with elevate():
            if company_id:
                with as_company(company_id):
                    await cls.filter(key=key, company__id__eq=company_id).delete()
            else:
                await cls.filter(key=key, company__isnull=True).delete()

        # Invalidate cache for this key — same as set_value. `get_value` caches a miss as
        # None, but it caches a HIT too, so without this a cleared setting keeps reading
        # back its old value for the rest of the env's life: the row is gone from the table
        # while every reader still sees it set. That's the read path for "leave blank to use
        # the default", so a stale hit means clearing a setting silently does nothing.
        _forget_cached(key, company_id)
        # Clearing a setting can reveal or hide a gated menu/field just as setting it can.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()

    async def get_values_batch(cls, keys: list, company_id: int = None) -> dict:
        """
        Get multiple configuration values in a single batch query.

        Args:
            keys: List of keys to fetch
            company_id: Company ID for company-specific values

        Returns:
            Dictionary mapping key -> deserialized value (None if not found)

        Lookup order for each key:
        1. Company-specific value (if company_id provided)
        2. Global value (company=NULL)

        Values are cached per-request to avoid repeated database queries.
        """
        if not keys:
            return {}

        # Use request-level cache to avoid repeated DB queries
        env = env_ctx.get()
        if not hasattr(env, "_company_config_cache"):
            env._company_config_cache = {}

        result = {}
        keys_to_fetch = []

        # Check cache first for each key
        for key in keys:
            cache_key = (key, company_id)
            if cache_key in env._company_config_cache:
                result[key] = env._company_config_cache[cache_key]
            else:
                keys_to_fetch.append(key)
                result[key] = None  # Default to None

        # If all keys were cached, return early
        if not keys_to_fetch:
            return result

        # Fetch uncached keys from DB (elevated - internal system operation). Scoped to the
        # company being asked about — see get_value; the batch path fed the same wrong
        # answers to every `company_scoped` non-stored field at once.
        with elevate():
            if company_id:
                # Get both company-specific and global records
                with as_company(company_id):
                    records = await cls.filter(
                        Q(key__in=keys_to_fetch) & (Q(company__id__eq=company_id) | Q(company__isnull=True))
                    ).all()
            else:
                # Only global records
                records = await cls.filter(Q(key__in=keys_to_fetch) & Q(company__isnull=True)).all()

        # Process records - company-specific takes precedence over global
        global_values = {}
        company_values = {}

        for record in records:
            key = record.key
            value = cls._deserialize(record.value)
            if record.company_id is None:
                global_values[key] = value
            else:
                company_values[key] = value

        # Merge: company-specific overrides global, and cache results
        for key in keys_to_fetch:
            if key in company_values:
                result[key] = company_values[key]
            elif key in global_values:
                result[key] = global_values[key]
            # Cache the result (even if None, to avoid re-querying)
            env._company_config_cache[(key, company_id)] = result[key]

        return result

    def _serialize(cls, value) -> str:
        """Serialize a value to JSON string. A date or time is stored as its ISO text — what
        `Date.from_db_value` reads back (see `Configuration.get_config`); handed over as a
        `date` it raised "not JSON serializable", so no company-scoped Date setting (a lock
        date) could be stored."""
        if value is None:
            return None
        from fullfinity.engine.columnar import _json_safe

        return json.dumps(value, default=_json_safe)

    def _deserialize(cls, value: str):
        """Deserialize a JSON string to a value."""
        if value is None:
            return None
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value


def _forget_cached(key, company_id):
    """Drop the cached reads a write to (key, company_id) makes wrong.

    A company with no value of its own reads the shared one (stored with no company) and
    that answer is cached under the COMPANY's key. So a write to one company's value stales
    only that company's entry, but a write to the shared value stales every company's that
    fell back to it — dropping only the shared entry left them reading the old value for the
    rest of the request.
    """
    cache = getattr(env_ctx.get(), "_company_config_cache", None)  # absent until the first read
    if not cache:
        return
    if company_id:
        cache.pop((key, company_id), None)
        return
    for cached_key in [k for k in cache if k[0] == key]:
        del cache[cached_key]
