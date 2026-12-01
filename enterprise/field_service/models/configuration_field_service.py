# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationFieldService(Model):
    """Field Service settings, added to the base Configuration and surfaced on the
    Field Service Setup tab. All company-scoped so each company runs its own defaults,
    map and geocoding provider."""

    __inherit__ = "Configuration"

    # === Defaults ===
    field_service_default_team = ManyToOne(
        "FieldServiceTeam",
        related_name="config_field_service_default",
        description="Default Team",
        on_delete="SET NULL",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="Team applied to a new field service order that doesn't specify one.",
        # Blank RESOLVES — see `_resolve_field_service_team`.
        default=lambda self: self._resolve_field_service_team(),
    )
    field_service_default_warehouse = ManyToOne(
        "Warehouse",
        related_name="config_field_service_default",
        description="Default Warehouse",
        on_delete="SET NULL",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="Warehouse whose stock supplies spare parts, and whose Field Service "
        "consumption location parts are consumed into, when an order does not specify one.",
        # Blank RESOLVES to the company's main warehouse — the same answer
        # `Warehouse.default_for` gives a new order when this is left blank.
        default=lambda self: get_model("Warehouse").main_for_company(env_ctx.get().company_id),
    )

    async def _resolve_field_service_team(self):
        """The team the module ships in data/, by its identifier; if that one was deleted
        or archived, the company's oldest team. Every team is a valid place for an order
        to land, so falling back to one beats opening orders with none — but in a defined
        order, never whichever row the database returns first. Blank only when the company
        has no team at all (the shipped one comes back on the next module update)."""
        Team = get_model("FieldServiceTeam")
        return await Team.filter(identifier="field_service_team_default").first() or (
            await Team.filter().order_by("id ASC").first()
        )

    # === Features ===
    field_service_require_signature = Boolean(
        default=True,
        description="Require Customer Signature",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="A job cannot be marked Done until the customer has signed the worksheet.",
    )
    field_service_require_photos = Boolean(
        default=True,
        description="Require Proof Photos",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="A job cannot be marked Done until at least one proof-of-completion photo is attached.",
    )

    # === Map & Geocoding ===
    field_service_map_tile_url = Char(
        max_length=255,
        default="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
        description="Map Tile URL",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="Leaflet raster tile URL template. Defaults to OpenStreetMap; point at "
        "your own tile server or a keyed provider for production traffic.",
    )
    field_service_leaflet_js_url = Char(
        max_length=255,
        default="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js",
        description="Leaflet JS URL",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="Where the map library is loaded from. Override with a self-hosted copy "
        "for an air-gapped deployment.",
    )
    field_service_leaflet_css_url = Char(
        max_length=255,
        default="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css",
        description="Leaflet CSS URL",
        company_scoped=True, groups=["field_service_manager_group"],
    )
    field_service_leaflet_cluster_js_url = Char(
        max_length=255,
        default="https://unpkg.com/leaflet.markercluster@1.5.3/dist/leaflet.markercluster.js",
        description="Leaflet MarkerCluster JS URL",
        company_scoped=True, groups=["field_service_manager_group"],
    )
    field_service_leaflet_cluster_css_url = Char(
        max_length=512,
        default="https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.css,"
        "https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.Default.css",
        description="Leaflet MarkerCluster CSS URLs",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="Comma-separated CSS URLs for the marker-cluster plugin.",
    )
    field_service_geocoding_provider = Selection(
        choices=["Nominatim", "Mapbox"],
        default="Nominatim",
        description="Geocoding Provider",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="Nominatim (OpenStreetMap) is free with no key. Mapbox needs an API key.",
    )
    field_service_geocoding_url = Char(
        max_length=255,
        description="Geocoding Endpoint",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="Override the provider's base URL (e.g. a self-hosted Nominatim). Leave "
        "blank to use the provider default.",
    )
    field_service_geocoding_api_key = Char(
        max_length=255,
        description="Geocoding API Key",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="Required for Mapbox; unused by Nominatim.",
    )

    # === Live location ===
    field_service_live_share_minutes = Integer(
        default=30,
        description="Live Share Duration (minutes)",
        company_scoped=True, groups=["field_service_manager_group"],
        hint="How long a technician's opt-in live-location share stays active before "
        "it auto-expires.",
    )
