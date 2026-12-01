# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Address → (latitude, longitude) geocoding.

Provider-agnostic and configuration-driven so a self-hosted deployment works with
zero setup (OpenStreetMap's Nominatim, free) and can point at its own key/self-hosted
endpoint when it outgrows the public service. Never called on a hot render path — the
map reads pre-stored coordinates; this only runs on the geocode button and the daily
backfill cron.

Underscore-prefixed so it is not picked up by model discovery; imported directly by
``field_service_order``.
"""

# outbound: reads a public geocoding service.
from fullfinity.engine.base import get_model

# Public defaults. Both work with no API key; Nominatim asks callers to identify
# themselves with a User-Agent, which we do.
_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_MAPBOX_URL = "https://api.mapbox.com/geocoding/v5/mapbox.places"
_USER_AGENT = "Fullfinity-FieldService/1.0"
_TIMEOUT = 8.0


async def _config(company_id, key, default=None):
    Configuration = get_model("Configuration")
    value = await Configuration.get_config(key, company_id)
    return value if value not in (None, "") else default


async def geocode_address(address: str, company_id=None):
    """Return ``(latitude, longitude)`` for a free-text address, or ``None``.

    Best-effort: any provider/network error resolves to ``None`` (the caller leaves
    the coordinates unset for the backfill cron to retry). Never raises.
    """
    address = (address or "").strip()
    if not address:
        return None

    try:
        import httpx
    except ImportError:  # httpx ships with the platform; guard keeps this importable
        return None

    provider = await _config(company_id, "field_service_geocoding_provider", "Nominatim")
    api_key = await _config(company_id, "field_service_geocoding_api_key")
    base_url = await _config(company_id, "field_service_geocoding_url")

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            if provider == "Mapbox":
                if not api_key:
                    return None
                url = f"{base_url or _MAPBOX_URL}/{httpx.URL(address)}.json"
                resp = await client.get(url, params={"access_token": api_key, "limit": 1})
                resp.raise_for_status()
                features = (resp.json() or {}).get("features") or []
                if not features:
                    return None
                lon, lat = features[0]["center"]  # Mapbox returns [lon, lat]
                return (float(lat), float(lon))

            # Default: Nominatim (OpenStreetMap)
            resp = await client.get(
                base_url or _NOMINATIM_URL,
                params={"q": address, "format": "json", "limit": 1},
                headers={"User-Agent": _USER_AGENT},
            )
            resp.raise_for_status()
            results = resp.json() or []
            if not results:
                return None
            return (float(results[0]["lat"]), float(results[0]["lon"]))
    except Exception:
        return None


async def contact_address_string(contact):
    """Build a geocodable one-line address from a Contact's raw address fields.

    Deliberately avoids ``formatted_address`` (HTML, ``<br>``-joined) — a geocoder
    wants a clean comma-separated line.
    """
    if not contact:
        return ""
    await contact.fetch_related("state", "country")
    parts = [
        contact.street,
        contact.street2,
        contact.city,
        contact.state.name if contact.state else None,
        contact.zip,
        contact.country.name if contact.country else None,
    ]
    return ", ".join(p for p in parts if p)
