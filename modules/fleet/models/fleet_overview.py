# SPDX-License-Identifier: Apache-2.0
from datetime import timedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.utils import is_zero, round_money
from fullfinity.engine.Q import Count, Max, Min


class FleetOverview(Model):
    """The fleet at a glance — a transient dashboard of size, running cost, upcoming
    renewals and servicing, with click-through to the underlying records. Values are
    computed on load and recomputed when the vehicle-model filter or the period changes.

    The vehicles, renewals and open services are the state of things now; fuel spend and the
    running cost per distance are activity, so they are for the chosen period and compared with
    the period before."""

    _verbose_name = "Fleet Overview"
    _transient = True
    _compared_figures = ("fuel_cost", "avg_cost_per_km")

    currency = ManyToOne(
        "Currency",
        related_name="fleet_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )
    vehicle_model = ManyToOne(
        "VehicleModel",
        related_name="fleet_overviews",
        description="Model",
        store=False,
        on_delete="SET NULL",
        hint="Filter all metrics by vehicle model",
    )

    # --- KPIs ---
    total_vehicles = Integer(description="Vehicles", store=False)
    active_vehicles = Integer(description="On the Road", store=False)
    fuel_cost = Monetary(description="Fuel", store=False, currency_field="currency",
                         hint="Fuel entries dated in the period.")
    avg_cost_per_km = Monetary(description="Avg Cost / Distance", store=False, currency_field="currency",
                            hint="Fuel spent in the period over the distance driven in it.")
    upcoming_renewals = Integer(description="Renewals Due (30d)", store=False)
    services_due = Integer(description="Services Open", store=False)

    # --- charts ---
    fuel_trend = JSON(description="Fuel Spend Trend", store=False)
    vehicles_by_fuel = JSON(description="Vehicles by Fuel Type", store=False)

    # --- lists ---
    renewals_list = JSON(description="Upcoming Renewals", store=False)
    attention_vehicles = JSON(description="Vehicles Needing Attention", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        company_ids = env.active_company_ids

        metrics = await cls._compute(env, model_id=None, company_ids=company_ids,
                                     period=defaults.get("period") or cls._default_period)
        defaults.update(metrics)
        return defaults

    @Model.ui_effect("vehicle_model", "period")
    async def on_model_change(self):
        env = env_ctx.get()
        model_id = None
        if self.vehicle_model:
            await self.fetch_related("vehicle_model")
            model_id = self.vehicle_model.id
        metrics = await self._compute(env, model_id=model_id, company_ids=env.active_company_ids,
                                      period=self.period or self._default_period)
        for key, value in metrics.items():
            setattr(self, key, value)

    async def _compute(cls, env, model_id=None, company_ids=None, period="Last 30 Days"):
        # Every figure is read through the ORM, so it honours record rules and leaves archived
        # vehicles out. Fuel spend is added up in the overview's currency: a fuel entry's
        # total is in ITS currency, and adding a dollar refuel to a euro one as plain numbers
        # is a figure no one can read.
        Equipment = get_model("Equipment")
        currency = await get_user_company_currency(None)
        Contract = get_model("VehicleContract")
        Request = get_model("MaintenanceRequest")

        today = await company_today()
        horizon = today + timedelta(days=30)

        cid = Q(company__id__in=company_ids) if company_ids else Q()
        veh = Q(is_vehicle=True)
        model_q = Q(vehicle_model__id=model_id) if model_id else Q()
        base = cid & veh & model_q

        m = {}
        m["total_vehicles"] = await Equipment.filter(base & Q(active=True)).count()
        m["active_vehicles"] = await Equipment.filter(base & Q(state="Operational")).count()
        m["upcoming_renewals"] = await Contract.filter(
            Q(vehicle__is_vehicle=True)
            & (Q(vehicle__vehicle_model__id=model_id) if model_id else Q())
            & Q(state="Active")
            & Q(end_date__gte=today)
            & Q(end_date__lte=horizon)
        ).count()
        m["services_due"] = await Request.filter(
            Q(equipment__is_vehicle=True)
            & (Q(equipment__vehicle_model__id=model_id) if model_id else Q())
            & Q(stage__is_done=False)
        ).count()

        m.update(await compared(period, await cls._cost_figures(model_id, company_ids, currency)))

        m["fuel_trend"] = await cls._fuel_trend(await reporting_period(period), model_id, company_ids, currency)
        m["vehicles_by_fuel"] = await cls._by_fuel(env, model_id, company_ids)
        m["renewals_list"] = await cls._renewals(env, today, model_id, company_ids)
        m["attention_vehicles"] = await cls._attention(env, today, model_id, company_ids)
        return m

    async def _cost_figures(cls, model_id, company_ids, currency):
        """The overview's figures for one period (`periods.compared` runs it for the period and
        the one before): fuel spend, and fuel spend over the distance driven."""
        FuelLog = get_model("FuelLog")
        Equipment = get_model("Equipment")

        # A fuel entry has no company of its own — it is its vehicle's — so the company
        # filter goes through the vehicle, as the trend's does, and the two figures agree.
        cid = Q(vehicle__company__id__in=company_ids) if company_ids else Q()
        model_q = Q(vehicle__vehicle_model__id=model_id) if model_id else Q()
        veh_q = (
            (Q(company__id__in=company_ids) if company_ids else Q())
            & Q(is_vehicle=True)
            & (Q(vehicle_model__id=model_id) if model_id else Q())
        )
        vehicle_ids = [vehicle.id for vehicle in await Equipment.filter(veh_q).all()]

        async def figures(window):
            dated = Q(date__gte=window.start) & Q(date__lt=window.end)
            fuel = await FuelLog.filter(cid & model_q & Q(vehicle__is_vehicle=True) & dated).sum(
                "total", in_currency=currency
            )
            if not vehicle_ids:
                return {"fuel_cost": fuel, "avg_cost_per_km": 0.0}

            # Fleet-wide cost/distance: the period's fuel spend over the distance driven in
            # it. A vehicle's distance is from its last reading before the period (or, with
            # none, its first in the period) to its last in the period; an entry without a
            # reading (0) says nothing about distance.
            logs = FuelLog.filter(Q(vehicle__id__in=vehicle_ids))
            in_period = logs.filter(dated)
            total_cost = await in_period.sum("total", in_currency=currency)
            spans = await (
                in_period.filter(Q(odometer__neq=0))
                .order_by()
                .annotate(readings=Count("id"), low=Min("odometer"), high=Max("odometer"))
                .group_by("vehicle__id")
                .all()
            )
            earlier = await (
                logs.filter(Q(odometer__neq=0) & Q(date__lt=window.start))
                .order_by()
                .annotate(last=Max("odometer"))
                .group_by("vehicle__id")
                .all()
            )
            baseline = {row["vehicle__id"]: float(row["last"]) for row in earlier}
            total_distance = 0.0
            for row in spans:
                high = float(row["high"])
                if row["vehicle__id"] in baseline:
                    total_distance += max(high - baseline[row["vehicle__id"]], 0.0)
                elif int(row["readings"]) >= 2:
                    total_distance += high - float(row["low"])
            cost_per_km = (total_cost / total_distance) if not is_zero(total_distance, digits=2) else 0.0  # km, not money
            return {"fuel_cost": fuel, "avg_cost_per_km": cost_per_km}

        return figures

    async def _fuel_trend(cls, window, model_id, company_ids, currency):
        """Fuel spend across the period, by entry date — by day, week or month."""
        cid = Q(vehicle__company__id__in=company_ids) if company_ids else Q()
        model_q = Q(vehicle__vehicle_model__id=model_id) if model_id else Q()
        by_day = await (
            get_model("FuelLog")
            .filter(cid & model_q & Q(vehicle__is_vehicle=True) & Q(date__gte=window.start) & Q(date__lt=window.end))
            .sum_by("total", "date", in_currency=currency)
        )
        return window.trend({day: {"Spend": amount} for day, amount in by_day.items()}, ("Spend",),
                            round_to=lambda value: round_money(value, currency))

    async def _by_fuel(cls, env, model_id, company_ids):
        Equipment = get_model("Equipment")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        model_q = Q(vehicle_model__id=model_id) if model_id else Q()
        data = []
        for fuel in ["Diesel", "Petrol", "Electric", "Hybrid", "LPG", "CNG"]:
            count = await Equipment.filter(
                cid & Q(is_vehicle=True) & Q(active=True) & Q(fuel_type=fuel) & model_q
            ).count()
            if count:
                data.append({"fuel": fuel, "Count": count})
        return data

    async def _renewals(cls, env, today, model_id, company_ids):
        Contract = get_model("VehicleContract")
        model_q = Q(vehicle__vehicle_model__id=model_id) if model_id else Q()
        contracts = (
            await Contract.filter(
                model_q
                & Q(vehicle__is_vehicle=True)
                & Q(state="Active")
                & Q(end_date__isnull=False)
                & Q(end_date__gte=today)
            )
            .prefetch_related("vehicle")
            .order_by("end_date ASC")
            .limit(10)
            .all()
        )
        items = []
        for contract in contracts:
            items.append(
                {
                    "id": contract.id,
                    "name": contract.name,
                    "type": contract.contract_type,
                    "vehicle": contract.vehicle.name if contract.vehicle else "—",
                    "due": format_localized(contract.end_date, "%d %b %Y") if contract.end_date else "—",
                }
            )
        return items

    async def _attention(cls, env, today, model_id, company_ids):
        Equipment = get_model("Equipment")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        model_q = Q(vehicle_model__id=model_id) if model_id else Q()
        vehicles = (
            await Equipment.filter(
                cid & Q(is_vehicle=True) & Q(state="Under Maintenance") & model_q
            )
            .order_by("name ASC")
            .limit(10)
            .all()
        )
        items = []
        for vehicle in vehicles:
            plate = vehicle.license_plate or "—"
            items.append(
                {
                    "id": vehicle.id,
                    "name": vehicle.name,
                    "plate": plate,
                    "state": vehicle.state or "—",
                }
            )
        return items

    # === quick actions ===
    async def action_open_contract(self, item_id=None, **kwargs):
        """Open the contract behind a row of the overview lists."""
        if not item_id:
            raise UserError("No contract specified.")
        return await get_action(identifier="fleet_contract_action", model="VehicleContract", record_id=item_id)

    async def action_open_vehicle(self, item_id=None, **kwargs):
        """Open the vehicle behind a row of the overview lists."""
        if not item_id:
            raise UserError("No vehicle specified.")
        return await get_action(identifier="fleet_vehicle_action", model="Equipment", record_id=item_id)

    async def action_new_vehicle(self):
        return await get_action(identifier="fleet_vehicle_action", model="Equipment", record_id="new")

    async def action_view_vehicles(self):
        return await get_action(identifier="fleet_vehicle_action")

    async def action_view_renewals(self):
        return await get_action(identifier="fleet_contract_action", global_filter="Q(state='Active')")

    async def action_view_fuel(self):
        """The fuel entries the period's Fuel figure counted."""
        window = await reporting_period(self.period or self._default_period)
        filter_q = (f"Q(vehicle__is_vehicle=True) & Q(date__gte={window.start.isoformat()!r})"
                  f" & Q(date__lt={window.end.isoformat()!r})")
        if self.vehicle_model:
            await self.fetch_related("vehicle_model")
            filter_q = f"{filter_q} & Q(vehicle__vehicle_model__id={self.vehicle_model.id})"
        return await get_action(identifier="fleet_fuel_log_action", global_filter=filter_q)
