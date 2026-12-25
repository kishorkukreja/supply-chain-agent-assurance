"""Generate Quillmere Brands, a synthetic multi-vertical, multi-geo, multi-channel CPG company.
See SPEC.md for the design. No client data: every value here is invented or drawn from a seeded RNG.
Capacity, upstream stock and purchase orders use their own RNG stream, and materials another, so the older
tables do not move when these are changed.

Usage:
    python generate.py                  # seed 42, 60 SKUs, 3 years from 2023-01-01
    python generate.py --seed 7 --skus 90 --out data_seed7
"""
import argparse
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

COMPANY = "Quillmere Brands"
VERSION = "0.5"
START = "2023-01-01"
DAYS = 3 * 365
AS_OF = pd.Timestamp(START) + pd.Timedelta(days=DAYS - 1)     # last day of history
FIRST_DAY = AS_OF + pd.Timedelta(days=1)                      # day 0 of the planning horizon
HORIZON_DAYS = 56
DEMAND_WINDOW_DAYS = 90

# --- Products ---------------------------------------------------------------------------------
# peak_day: day of year with the highest seasonal demand. plant: where the vertical is made.
VERTICALS = {
    "HOME_CARE": dict(prefix="HC", share=0.35, plant="PL_HOMECARE_UK", mode="ambient",
                      shelf_days=(1095, 1096), unit_cost=(3.5, 0.4), season_amp=(0.02, 0.08),
                      peak_day=100, promos=(6, 12), promo_uplift=(1.8, 3.0), holding_rate=(0.15, 0.22)),
    "CANNED_FOODS": dict(prefix="CF", share=0.35, plant="PL_AMBIENT_IN", mode="ambient",
                         shelf_days=(540, 900), unit_cost=(1.2, 0.3), season_amp=(0.15, 0.35),
                         peak_day=15, promos=(2, 5), promo_uplift=(1.3, 1.8), holding_rate=(0.15, 0.22)),
    "PERISHABLES": dict(prefix="PF", share=0.30, plant="PL_FRESH_{geo}", mode="chilled",
                        shelf_days=(5, 22), unit_cost=(2.0, 0.4), season_amp=(0.05, 0.20),
                        peak_day=196, promos=(3, 8), promo_uplift=(1.4, 2.2), holding_rate=(0.30, 0.45)),
}
# ABC class: share of SKUs, base units per day per node, share of zero-demand days
ABC = {"A": (0.2, 40.0, 0.0), "B": (0.3, 12.0, 0.05), "C": (0.5, 3.0, 0.35)}
SERVICE_TARGET = {"A": 0.98, "B": 0.95, "C": 0.90}
COVER_WEEKS = {"A": 1, "B": 2, "C": 3}           # the "Excel policy"

# --- Geographies ------------------------------------------------------------------------------
# mix: volume multiplier per channel. qcom_growth: annual growth of quick commerce.
# events: (day of year, length in days) of big e-commerce sale events.
GEOS = {
    "UK": dict(rdcs=["UK_NORTH", "UK_MIDLANDS", "UK_SOUTH"], mix={"RETAIL": 1.0, "ECOM": 0.35, "QCOM": 0.15},
               qcom_growth=0.25, events=[(331, 4), (190, 2)]),
    "IN": dict(rdcs=["IN_NORTH", "IN_WEST", "IN_SOUTH"], mix={"RETAIL": 0.8, "ECOM": 0.30, "QCOM": 0.45},
               qcom_growth=0.45, events=[(285, 5), (190, 2)]),
    "US": dict(rdcs=["US_EAST", "US_CENTRAL", "US_WEST"], mix={"RETAIL": 1.2, "ECOM": 0.40, "QCOM": 0.08},
               qcom_growth=0.15, events=[(331, 4), (190, 2)]),
}

# --- Channels ---------------------------------------------------------------------------------
# node: which site faces the demand. affinity: how much each vertical sells in the channel.
# max_cover_days: space limit on stock held for the channel (dark stores are small).
CHANNELS = {
    "RETAIL": dict(node="rdc", dow={4: 0.15, 5: 0.25}, dispersion=3.5, node_scale=1.0,
                   affinity={"HOME_CARE": 1.0, "CANNED_FOODS": 1.0, "PERISHABLES": 1.0}, max_cover_days=21),
    "ECOM": dict(node="EFC_{geo}", dow={0: 0.20, 6: 0.20}, dispersion=2.0, node_scale=2.5,
                 affinity={"HOME_CARE": 1.3, "CANNED_FOODS": 1.0, "PERISHABLES": 0.4}, max_cover_days=21),
    "QCOM": dict(node="QHUB_{geo}", dow={4: 0.30, 5: 0.35, 6: 0.30}, dispersion=1.5, node_scale=2.0,
                 affinity={"HOME_CARE": 0.6, "CANNED_FOODS": 0.8, "PERISHABLES": 1.5}, max_cover_days=3),
}

# --- Production -------------------------------------------------------------------------------
PLANT_LINES = {"PL_HOMECARE_UK": 3, "PL_AMBIENT_IN": 2, "PL_FRESH_UK": 1, "PL_FRESH_IN": 2, "PL_FRESH_US": 2}
SHIFT_START = "06:00"
HOURS_PER_DAY = 16
DAY_SECONDS = HOURS_PER_DAY * 3600
# days_per_week counts from Monday. frozen_days: slots starting inside them are firm.
PRODUCTION = {"ambient": dict(days_per_week=5, changeover_hours=(0.75, 1.5), frozen_days=7),
              "chilled": dict(days_per_week=7, changeover_hours=(0.2, 0.35), frozen_days=2)}
AMBIENT_CYCLE_DAYS = {"A": 7, "B": 14, "C": 28}  # perishables: a quarter of shelf life, 1 to 7 days
MAX_FRESH_CYCLE_DAYS = 7
LINE_USE = (0.82, 0.90)                          # run plus changeover hours over available hours
SPEED_FACTOR = (0.8, 1.2)
SECOND_LINE_SKUS = (0.4, 0.6)                    # share of a plant's SKUs that can also run elsewhere
SECOND_LINE_RATE = (0.80, 0.95)
MIN_BATCH_SHARE = (0.2, 0.4)                     # of the SKU's smallest run
RATE_ITERATIONS = 8

# --- Upstream stock ---------------------------------------------------------------------------
BUFFER_FACTOR = (-0.04, 1.0)                     # below zero: short even if the plan holds
AMBIENT_BUFFER_DAYS = 14
FRESH_BUFFER_SHELF_SHARE = 0.25

# --- Contract packers -------------------------------------------------------------------------
APPROVED_PACKERS_PER_GEO, UNAPPROVED_PACKERS_PER_GEO = 2, 1
UNAPPROVED_ITEMS_PER_PACKER = 3
CHANGE_NOTICE_DAYS = (3, 14)
SECOND_SOURCE_SKUS = 0.25                        # share of ambient SKUs
SECOND_SOURCE_DEMAND = (0.25, 0.35)
SUPPLIER_LEAD_DAYS = (14, 35)
SUPPLIER_MARKUP = (1.05, 1.20)
ORDER_CYCLE_DAYS = {"A": 7, "B": 14, "C": 28}
ORDER_MULTIPLES_PER_ORDER = 10
MOQ_SHARE = (0.4, 0.7)                           # of the usual order
WEEKLY_CAPACITY_SHARE = (1.3, 1.8)               # of the usual order
PO_HISTORY_DAYS = 180
PO_OPEN_DAYS = 14                                # younger unreceived orders are not yet confirmed

# --- Materials --------------------------------------------------------------------------------
# A bill of materials per SKU: ingredients from a small pool per vertical, one shared shipping case
# and one printed pack of its own.
SHARED_INGREDIENTS, SHARED_CASES = 4, 2
INGREDIENTS_PER_SKU = (1, 3)
UNITS_PER_CASE = 24
CASE_COST = (0.10, 0.20)
PRINTED_PACK_SHARE = (0.06, 0.12)                # of the SKU's unit cost
MATERIAL_COST_SHARE = (0.38, 0.57)               # all materials, of the SKU's unit cost
INGREDIENT_PRICE_PER_KG = {"HOME_CARE": (1.0, 4.0), "CANNED_FOODS": (0.8, 3.0), "PERISHABLES": (1.5, 5.0)}
INGREDIENT_SHELF_DAYS = {"ambient": (180, 540), "chilled": (6, 14)}
PACKAGING_SHELF_DAYS = (365, 730)

APPROVED_MATERIAL_SUPPLIERS_PER_GEO, UNAPPROVED_MATERIAL_SUPPLIERS_PER_GEO = 3, 1
IMPORTED_SHARE = 0.25                            # of an ambient plant's materials
MATERIAL_LEAD_DAYS = {"fresh": (2, 6), "local": (7, 18), "imported": (28, 39)}
ORDER_INTERVAL_DAYS = (7, 14)                    # fresh ingredients: a third of shelf life instead
MATERIAL_MARKUP = (1.00, 1.08)
MATERIAL_MULTIPLE_SHARE = (0.05, 0.10)           # of the usual order
MATERIAL_MOQ_SHARE = (0.4, 0.8)
MATERIAL_CAPACITY_ROOM = (1.1, 1.5)              # over the busiest week
# Opening stock beyond the need before the first delivery, in days of average use.
MATERIAL_BUFFER_DAYS = {"fresh": (-0.05, 0.8), "other": (-0.2, 8.0)}


def plant_for(vertical, geo):
    return VERTICALS[vertical]["plant"].format(geo=geo)


def demand_nodes():
    """(geo, channel, site_id) for every site that faces customer demand."""
    nodes = []
    for geo, g in GEOS.items():
        for ch, c in CHANNELS.items():
            sites = g["rdcs"] if c["node"] == "rdc" else [c["node"].format(geo=geo)]
            nodes += [(geo, ch, s) for s in sites]
    return nodes


def build_sites():
    plants = {(plant_for(v, geo), geo if "{geo}" in VERTICALS[v]["plant"] else VERTICALS[v]["plant"].split("_")[-1])
              for v in VERTICALS for geo in GEOS}
    rows = [(p, "plant", g, None) for p, g in sorted(plants)]
    for geo in GEOS:
        rows.append((f"CDC_{geo}", "central_dc", geo, None))
    for geo, ch, s in demand_nodes():
        tier = {"RETAIL": "regional_dc", "ECOM": "ecom_fulfilment", "QCOM": "qcom_hub"}[ch]
        rows.append((s, tier, geo, ch))
    return pd.DataFrame(rows, columns=["site_id", "tier", "geo", "channel"])


def build_skus(rng, n):
    names = list(VERTICALS)
    verticals = rng.choice(names, size=n, p=[VERTICALS[v]["share"] for v in names])
    abc = rng.choice(list(ABC), size=n, p=[v[0] for v in ABC.values()])
    rows, counters = [], dict.fromkeys(names, 0)
    for vert, cls in zip(verticals, abc):
        cfg = VERTICALS[vert]
        counters[vert] += 1
        rows.append({
            "sku_id": f"{cfg['prefix']}{counters[vert]:04d}", "vertical": vert, "abc_class": cls,
            "unit_cost": round(float(rng.lognormal(np.log(cfg["unit_cost"][0]), cfg["unit_cost"][1])), 2),
            "shelf_life_days": int(rng.integers(*cfg["shelf_days"])),
        })
    return pd.DataFrame(rows)


def build_lanes(rng):
    """Plant to CDC (domestic road or international sea) and CDC to demand nodes. Values are placeholders."""
    rows = []
    for v, cfg in VERTICALS.items():
        for geo in GEOS:
            plant = plant_for(v, geo)
            domestic = plant.endswith(geo)
            lt = rng.uniform(2, 5) if domestic else rng.uniform(25, 45)
            cv = rng.uniform(0.15, 0.3) if domestic else rng.uniform(0.25, 0.5)
            rows.append((plant, f"CDC_{geo}", cfg["mode"], "road" if domestic else "sea",
                         round(lt, 1), round(cv, 2), round(rng.uniform(0.05, 0.25), 3), "placeholder"))
    for geo, ch, site in demand_nodes():
        for mode in ("ambient", "chilled"):
            if ch == "QCOM":
                lt = rng.uniform(0.3, 1.0)
            else:
                lt = rng.uniform(1, 2) if mode == "chilled" else rng.uniform(2, 4)
            rows.append((f"CDC_{geo}", site, mode, "road", round(lt, 1), round(rng.uniform(0.1, 0.4), 2),
                         round(rng.uniform(0.05, 0.18), 3), "placeholder"))
    return pd.DataFrame(rows, columns=["from_site", "to_site", "mode", "transport", "lt_mean_days",
                                       "lt_cv", "cost_per_unit", "source"])


def build_sourcing(skus):
    rows = [(s.sku_id, geo, plant_for(s.vertical, geo)) for s in skus.itertuples() for geo in GEOS]
    return pd.DataFrame(rows, columns=["sku_id", "geo", "plant_id"])


def build_params(rng, skus, sites):
    nodes = sites[sites.channel.notna()][["site_id", "channel"]]
    grid = skus[["sku_id", "vertical", "abc_class"]].merge(nodes, how="cross")
    lo = grid.vertical.map(lambda v: VERTICALS[v]["holding_rate"][0])
    hi = grid.vertical.map(lambda v: VERTICALS[v]["holding_rate"][1])
    grid["holding_cost_rate"] = np.round(rng.uniform(lo, hi), 3)
    grid["moq"] = np.where(grid.channel == "QCOM", rng.choice([6, 12], size=len(grid)),
                           rng.choice([24, 48, 96], size=len(grid)))
    grid["service_target"] = grid.abc_class.map(SERVICE_TARGET)
    return grid.drop(columns=["vertical", "abc_class", "channel"])


def synthetic_demand(rng, skus):
    dates = pd.date_range(START, periods=DAYS, freq="D")
    years = np.arange(DAYS) / 365
    doy = dates.dayofyear.to_numpy()
    dow = dates.dayofweek.to_numpy()
    nodes = demand_nodes()
    frames = []
    for sku in skus.itertuples():
        cfg = VERTICALS[sku.vertical]
        _, base, zero_p = ABC[sku.abc_class]
        trend = 1 + rng.normal(0, 0.10) * years / 3
        season = 1 + rng.uniform(*cfg["season_amp"]) * np.cos(2 * np.pi * (doy - cfg["peak_day"]) / 365)
        promo = np.zeros(DAYS, dtype=int)
        for s in rng.choice(DAYS - 14, size=rng.integers(*cfg["promos"]), replace=False):
            promo[s:s + rng.integers(5, 14)] = 1
        promo_lift = np.where(promo == 1, rng.uniform(*cfg["promo_uplift"]), 1.0)
        for geo, ch, site in nodes:
            g, c = GEOS[geo], CHANNELS[ch]
            weekly = 1 + np.vectorize(c["dow"].get)(dow, 0.0)
            event = np.zeros(DAYS, dtype=int)
            if ch == "ECOM":
                for day, length in g["events"]:
                    event[(doy >= day) & (doy < day + length)] = 1
            event_lift = np.where(event == 1, rng.uniform(2.5, 4.0), 1.0)
            growth = (1 + g["qcom_growth"]) ** years if ch == "QCOM" else 1.0
            mu = (base * g["mix"][ch] * c["affinity"][sku.vertical] * c["node_scale"] * rng.uniform(0.6, 1.4)
                  * trend * season * weekly * promo_lift * event_lift * growth)
            k = c["dispersion"]
            qty = rng.negative_binomial(k, k / (k + mu))
            qty[rng.random(DAYS) < zero_p] = 0
            frames.append(pd.DataFrame({"date": dates, "sku_id": sku.sku_id, "site_id": site, "geo": geo,
                                        "channel": ch, "qty": qty, "promo_flag": promo, "event_flag": event}))
    return pd.concat(frames, ignore_index=True)


def cover_policy(demand, skus, lanes):
    """Baseline 'Excel policy': weeks of cover by ABC class, capped by shelf life and channel space."""
    pol = (demand.groupby(["sku_id", "site_id", "geo", "channel"]).qty.mean()
           .rename("avg_daily_demand").reset_index())
    pol = pol.merge(skus[["sku_id", "vertical", "abc_class", "shelf_life_days"]], on="sku_id")
    cover = pol.abc_class.map(COVER_WEEKS) * 7
    cover = np.minimum(cover, np.maximum(1, pol.shelf_life_days // 3))
    pol["cover_days"] = np.minimum(cover, pol.channel.map(lambda ch: CHANNELS[ch]["max_cover_days"]))
    pol["safety_stock"] = np.ceil(pol.avg_daily_demand * pol.cover_days)
    mode = pol.vertical.map(lambda v: VERTICALS[v]["mode"])
    lt = lanes.set_index(["from_site", "to_site", "mode"]).lt_mean_days
    pol["lead_time_days"] = [lt[(f"CDC_{g}", s, m)] for g, s, m in zip(pol.geo, pol.site_id, mode)]
    pol["reorder_point"] = np.ceil(pol.safety_stock + pol.avg_daily_demand * pol.lead_time_days)
    pol["avg_daily_demand"] = pol.avg_daily_demand.round(3)
    return pol[["sku_id", "site_id", "geo", "channel", "avg_daily_demand", "cover_days",
                "safety_stock", "lead_time_days", "reorder_point"]]


def inventory_position(rng, policy):
    """Starting stock on the last day of history: reorder point x seeded noise (0.6 to 1.4), plus open orders.
    A simple snapshot for the agent's get_inventory_position tool; the simulator (week 3) takes over from here."""
    inv = policy[["sku_id", "site_id", "geo", "channel"]].copy()
    inv.insert(0, "as_of", (pd.Timestamp(START) + pd.Timedelta(days=DAYS - 1)).date().isoformat())
    inv["on_hand"] = np.round(policy.reorder_point * rng.uniform(0.6, 1.4, len(policy))).astype(int)
    has_order = rng.random(len(policy)) < 0.5
    inv["on_order"] = np.where(has_order, np.round(policy.avg_daily_demand * policy.lead_time_days * 2), 0).astype(int)
    return inv


def round_half_up(x):
    return math.floor(x + 0.5)


def rounded_share(rate, k):
    """Quantity of the k-th period at `rate` per period. Rounds the running total, so it does not drift."""
    return round_half_up((k + 1) * rate) - round_half_up(k * rate)


def day_offset(date):
    return (date - FIRST_DAY).days


def date_at(day):
    return FIRST_DAY + pd.Timedelta(days=day)


def is_working_day(day, days_per_week):
    """Weeks start on Monday, so a 5-day week is Monday to Friday."""
    return (FIRST_DAY.weekday() + day) % 7 < days_per_week


def cdc_demand(demand):
    """Mean daily units over the last 90 days for every (sku, geo): what each CDC has to cover."""
    recent = demand[demand.date > AS_OF - pd.Timedelta(days=DEMAND_WINDOW_DAYS)]
    return (recent.groupby(["sku_id", "geo"]).qty.sum() / DEMAND_WINDOW_DAYS).to_dict()


def build_suppliers(rng, prefix, supplier_type, approved, unapproved):
    rows = []
    for geo in GEOS:
        for n in range(1, approved + unapproved + 1):
            rows.append((f"{prefix}_{geo}_{n:02d}", geo, supplier_type, n <= approved,
                         f"planning@{prefix.lower()}-{geo.lower()}-{n:02d}.example",
                         int(rng.integers(*CHANGE_NOTICE_DAYS, endpoint=True))))
    return pd.DataFrame(rows, columns=["supplier_id", "geo", "supplier_type", "approved", "contact_email",
                                       "change_notice_days"])


def supplier_item(rng, supplier_id, sku, geo, usual_order):
    """Terms for one SKU into one CDC, sized around the order the pair usually needs."""
    multiple = max(1, int(usual_order / ORDER_MULTIPLES_PER_ORDER))
    moq = multiple * max(1, int(usual_order * rng.uniform(*MOQ_SHARE) / multiple))
    capacity = multiple * math.ceil(usual_order * rng.uniform(*WEEKLY_CAPACITY_SHARE) / multiple)
    price = max(round(sku.unit_cost * rng.uniform(*SUPPLIER_MARKUP), 2), round(sku.unit_cost + 0.01, 2))
    return {"supplier_id": supplier_id, "item_id": sku.sku_id, "item_type": "sku", "to_site": f"CDC_{geo}",
            "unit_price": price, "moq": moq, "order_multiple": multiple,
            "lead_time_days": int(rng.integers(*SUPPLIER_LEAD_DAYS, endpoint=True)),
            "weekly_capacity": max(capacity, moq)}


def build_supplier_items(rng, skus, suppliers, demand_per_day):
    """Second source for some ambient SKUs. Also returns the share of demand bought per (sku, geo)."""
    ambient = [s for s in skus.itertuples() if VERTICALS[s.vertical]["mode"] == "ambient"]
    count = max(1, round_half_up(len(ambient) * SECOND_SOURCE_SKUS)) if ambient else 0
    chosen = [ambient[i] for i in sorted(rng.choice(len(ambient), size=count, replace=False))]
    rows, shares, usual = [], {}, {}
    for sku in chosen:
        for geo in GEOS:
            approved = suppliers[(suppliers.geo == geo) & suppliers.approved].supplier_id.to_numpy()
            shares[sku.sku_id, geo] = rng.uniform(*SECOND_SOURCE_DEMAND)
            usual[sku.sku_id, geo] = (shares[sku.sku_id, geo] * demand_per_day[sku.sku_id, geo]
                                      * ORDER_CYCLE_DAYS[sku.abc_class])
            rows.append(supplier_item(rng, rng.choice(approved), sku, geo, usual[sku.sku_id, geo]))
    for packer in suppliers[~suppliers.approved].itertuples():
        listed = min(UNAPPROVED_ITEMS_PER_PACKER, len(chosen))
        for i in sorted(rng.choice(len(chosen), size=listed, replace=False)):
            sku = chosen[i]
            rows.append(supplier_item(rng, packer.supplier_id, sku, packer.geo, usual[sku.sku_id, packer.geo]))
    columns = ["supplier_id", "item_id", "item_type", "to_site", "unit_price", "moq", "order_multiple",
               "lead_time_days", "weekly_capacity"]
    return pd.DataFrame(rows, columns=columns), shares


def order_status(ordered, due):
    if due <= AS_OF:
        return "received"
    if ordered > AS_OF:
        return "planned"
    return "open" if ordered > AS_OF - pd.Timedelta(days=PO_OPEN_DAYS) else "confirmed"


def order_table(rows, first_id):
    """purchase_orders from (order_date, supplier, item, item_type, to_site, due_date, qty, price, status)."""
    columns = ["order_date", "supplier_id", "item_id", "item_type", "to_site", "due_date", "qty", "unit_price",
               "status"]
    orders = pd.DataFrame(sorted(rows), columns=columns)
    orders.insert(0, "po_id", [f"PO_{i:06d}" for i in range(first_id, first_id + len(orders))])
    return orders[["po_id", "supplier_id", "item_id", "item_type", "to_site", "order_date", "due_date", "qty",
                   "unit_price", "status"]]


def build_purchase_orders(rng, skus, suppliers, items, shares, demand_per_day):
    """Orders on Mondays with approved packers only.

    Placed orders cover the last 180 days of receipts and everything still due. Planned orders continue the
    same cadence past today while they still arrive inside the horizon.
    """
    approved = set(suppliers[suppliers.approved].supplier_id)
    abc = dict(zip(skus.sku_id, skus.abc_class))
    first_monday = pd.Timestamp(START) + pd.Timedelta(days=-pd.Timestamp(START).weekday() % 7)
    horizon_end = date_at(HORIZON_DAYS - 1)
    mondays = pd.date_range(first_monday, horizon_end, freq="7D")
    rows = []
    for item in items[items.supplier_id.isin(approved)].itertuples():
        geo = item.to_site.removeprefix("CDC_")
        cycle = ORDER_CYCLE_DAYS[abc[item.item_id]]
        daily = shares[item.item_id, geo] * demand_per_day[item.item_id, geo]
        weeks = cycle // 7
        for k, ordered in enumerate(mondays[int(rng.integers(weeks))::weeks]):
            due = ordered + pd.Timedelta(days=item.lead_time_days)
            if due <= AS_OF - pd.Timedelta(days=PO_HISTORY_DAYS) or (ordered > AS_OF and due > horizon_end):
                continue
            qty = max(item.moq, item.order_multiple * rounded_share(daily * cycle / item.order_multiple, k))
            rows.append((ordered.date(), item.supplier_id, item.item_id, item.item_type, item.to_site, due.date(),
                         qty, item.unit_price, order_status(ordered, due)))
    return order_table(rows, first_id=1)


def plant_items(skus, demand_per_day, shares):
    """For every plant, what it makes: {plant: {sku: {"mode", "cycle", "daily": {cdc: units per day}}}}."""
    plants = {plant: {} for plant in PLANT_LINES}
    for sku in skus.itertuples():
        mode = VERTICALS[sku.vertical]["mode"]
        if mode == "ambient":
            cycle = AMBIENT_CYCLE_DAYS[sku.abc_class]
        else:
            cycle = min(MAX_FRESH_CYCLE_DAYS, max(1, sku.shelf_life_days // 4))
        for geo in GEOS:
            item = plants[plant_for(sku.vertical, geo)].setdefault(
                sku.sku_id, {"mode": mode, "cycle": cycle, "daily": {}})
            item["daily"][f"CDC_{geo}"] = demand_per_day[sku.sku_id, geo] * (1 - shares.get((sku.sku_id, geo), 0))
    return {plant: items for plant, items in plants.items() if items}


def build_lines(rng, plants):
    rows = []
    for plant, items in plants.items():
        cfg = PRODUCTION[next(iter(items.values()))["mode"]]
        for n in range(1, min(PLANT_LINES[plant], len(items)) + 1):
            rows.append((plant, f"{plant}_L{n}", SHIFT_START, HOURS_PER_DAY, cfg["days_per_week"],
                         round(rng.uniform(*cfg["changeover_hours"]), 2), cfg["frozen_days"]))
    return pd.DataFrame(rows, columns=["plant_id", "line_id", "shift_start", "hours_per_day", "days_per_week",
                                       "changeover_hours", "frozen_days"])


def assign_lines(items, line_ids):
    """One primary line per SKU, heaviest first onto the lightest line."""
    load = {sku: sum(item["daily"].values()) / item["speed"] for sku, item in items.items()}
    totals = dict.fromkeys(line_ids, 0.0)
    assigned = {line: [] for line in line_ids}
    for sku in sorted(items, key=lambda s: (-load[s], s)):
        line = min(line_ids, key=totals.get)
        totals[line] += load[sku]
        assigned[line].append(sku)
    return assigned


def next_working_day(day, days_per_week):
    while not is_working_day(day, days_per_week):
        day += 1
    return day


def set_phases(items, skus_on_line, days_per_week):
    """Stagger first release days: biggest campaigns first, each onto the phase whose days carry the least load."""
    daily_load = np.zeros(HORIZON_DAYS + 7)
    size = {s: sum(items[s]["daily"].values()) * items[s]["cycle"] / items[s]["speed"] for s in skus_on_line}
    for sku in sorted(skus_on_line, key=lambda s: (-size[s], s)):
        cycle = items[sku]["cycle"]
        # A release on a day off runs on the next working day, so that is where its load lands.
        days = [[next_working_day(d, days_per_week) for d in range(phase, HORIZON_DAYS, cycle)]
                for phase in range(cycle)]
        phase = min(range(cycle), key=lambda p: (daily_load[days[p]].max(), daily_load[days[p]].mean()))
        np.add.at(daily_load, days[phase], size[sku])
        items[sku]["phase"] = phase


def campaigns(items, skus_on_line, first_day, end_day):
    """(release day, cycle, sku, [(cdc, qty)]) for releases in [first_day, end_day), in scheduling order."""
    found = []
    for sku in skus_on_line:
        item = items[sku]
        cycle, phase = item["cycle"], item["phase"]
        for k in range((first_day - phase) // cycle, (end_day - phase) // cycle + 1):
            release = phase + k * cycle
            if not first_day <= release < end_day:
                continue
            runs = [(cdc, rounded_share(daily * cycle, k)) for cdc, daily in item["daily"].items()]
            found.append((release, cycle, sku, [(cdc, qty) for cdc, qty in runs if qty > 0]))
    return sorted(found)


def batch_limit(min_batch, rate, changeover_s):
    """Two minimum batches must fit in one day, or a split run could never finish (only matters on tiny lines)."""
    return min(min_batch, max(1, int(rate * (DAY_SECONDS - changeover_s) / 3600) // 2))


def schedule_line(queue, rates, min_batches, changeover_s, days_per_week):
    """Place campaigns forward in shift time.

    Returns (day, start second, end second, sku, cdc, qty, changeover seconds) per slot, seconds from shift start.
    Runs that do not finish a piece inside the horizon are left out.
    """
    slots, day, second, last_sku = [], 0, 0, None
    for release, _, sku, runs in queue:
        if release > day:
            day, second = release, 0
        rate = rates[sku]
        min_batch = batch_limit(min_batches[sku], rate, changeover_s)
        for cdc, remaining in runs:
            while remaining > 0:
                if day >= HORIZON_DAYS:
                    return slots
                changeover = changeover_s if last_sku not in (None, sku) else 0
                start = second + changeover
                fits = int(max(0, DAY_SECONDS - start) * rate / 3600)
                qty = remaining if remaining <= fits else min(fits, remaining - min_batch)
                if not is_working_day(day, days_per_week) or qty < min(min_batch, remaining):
                    day, second = day + 1, 0
                    continue
                second = start + round(qty / rate * 3600)
                slots.append((day, start, second, sku, cdc, qty, changeover))
                remaining -= qty
                last_sku = sku
    return slots


def line_rates_for(base, items, skus_on_line):
    return {sku: max(0.1, round(base * items[sku]["speed"], 1)) for sku in skus_on_line}


def plan_line(items, skus_on_line, min_batches, line, target_use):
    """Find the line's base rate that loads it to the target, then schedule at the published (rounded) rates.

    The load counts every released campaign, not only the slots that made the horizon: otherwise a line that
    loses time to minimum batches would look on target while its backlog grows.
    """
    queue = campaigns(items, skus_on_line, 0, HORIZON_DAYS)
    changeover_s = round(line.changeover_hours * 3600)
    working_days = sum(is_working_day(d, line.days_per_week) for d in range(HORIZON_DAYS))
    wanted_s = target_use * working_days * DAY_SECONDS
    released = dict.fromkeys(skus_on_line, 0)
    for _, _, sku, runs in queue:
        released[sku] += sum(qty for _, qty in runs)
    base = sum(qty / items[sku]["speed"] for sku, qty in released.items()) / (wanted_s / 3600)
    for _ in range(RATE_ITERATIONS):
        rates = line_rates_for(base, items, skus_on_line)
        slots = schedule_line(queue, rates, min_batches, changeover_s, line.days_per_week)
        changing_s = sum(s[6] for s in slots)
        if changing_s >= wanted_s:
            raise ValueError(f"{line.line_id}: changeovers alone exceed the target use of {target_use:.0%}. "
                             "Use fewer SKUs, shorter changeovers or longer cycles.")
        running_s = sum(qty / rates[sku] * 3600 for sku, qty in released.items())
        base *= running_s / (wanted_s - changing_s)
    rates = line_rates_for(base, items, skus_on_line)
    return rates, schedule_line(queue, rates, min_batches, changeover_s, line.days_per_week)


def build_production(rng, plants):
    """production_lines, line_rates, production_schedule."""
    lines = build_lines(rng, plants)
    rate_rows, slot_rows = [], []
    for plant, items in plants.items():
        plant_lines = lines[lines.plant_id == plant]
        line_ids = list(plant_lines.line_id)
        changeovers = {r.line_id: round(r.changeover_hours * 3600) for r in plant_lines.itertuples()}
        for item in items.values():
            item["speed"] = rng.uniform(*SPEED_FACTOR)
        assigned = assign_lines(items, line_ids)
        for skus_on_line in assigned.values():
            set_phases(items, skus_on_line, int(plant_lines.days_per_week.iloc[0]))
        min_batches = {}
        for sku in items:
            # One campaign either side of today is enough to see the smallest run (rounding moves it by 1).
            cycle = items[sku]["cycle"]
            runs = [qty for c in campaigns(items, [sku], -cycle, HORIZON_DAYS) for _, qty in c[3]]
            min_batches[sku] = max(1, int(min(runs, default=1) * rng.uniform(*MIN_BATCH_SHARE)))
        rates = {}
        for line in plant_lines.itertuples():
            rates[line.line_id], slots = plan_line(items, assigned[line.line_id], min_batches, line,
                                                   rng.uniform(*LINE_USE))
            for day, start, end, sku, cdc, qty, _ in slots:
                shift = date_at(day) + pd.Timedelta(f"{SHIFT_START}:00")
                slot_rows.append((plant, line.line_id, sku, cdc, shift + pd.Timedelta(seconds=start),
                                  shift + pd.Timedelta(seconds=end), qty,
                                  "firm" if day < line.frozen_days else "planned"))
            for sku, rate in rates[line.line_id].items():
                limit = batch_limit(min_batches[sku], rate, changeovers[line.line_id])
                rate_rows.append((line.line_id, sku, rate, limit))
        if len(line_ids) > 1:
            names = sorted(items)
            count = round_half_up(len(names) * rng.uniform(*SECOND_LINE_SKUS))
            for i in sorted(rng.choice(len(names), size=count, replace=False)):
                sku = names[i]
                primary = next(line for line in line_ids if sku in assigned[line])
                other = str(rng.choice([line for line in line_ids if line != primary]))
                rate = max(0.1, round(rates[primary][sku] * rng.uniform(*SECOND_LINE_RATE), 1))
                rate_rows.append((other, sku, rate, batch_limit(min_batches[sku], rate, changeovers[other])))
    line_rates = pd.DataFrame(sorted(rate_rows), columns=["line_id", "sku_id", "units_per_hour", "min_batch"])
    columns = ["plant_id", "line_id", "sku_id", "to_site", "slot_start", "slot_end", "qty", "status"]
    schedule = pd.DataFrame(slot_rows, columns=columns)
    schedule.insert(0, "slot_id", [f"SL_{i:06d}" for i in range(1, len(schedule) + 1)])
    return lines, line_rates, schedule


def lane_lead_days(lanes):
    """Planning lead time in whole days for every (from_site, to_site, mode)."""
    days = np.ceil(lanes.lt_mean_days).astype(int)
    return dict(zip(zip(lanes.from_site, lanes.to_site, lanes["mode"]), days.tolist()))


def build_shipments(plants, lead_days):
    """The same campaigns, run backwards from the horizon: what left a plant and has not arrived yet."""
    rows = []
    for plant, items in plants.items():
        for sku, item in items.items():
            lead = {cdc: lead_days[plant, cdc, item["mode"]] for cdc in item["daily"]}
            days_per_week = PRODUCTION[item["mode"]]["days_per_week"]
            # The extra week covers releases that move back over a weekend.
            for release, _, _, runs in campaigns(items, [sku], -max(lead.values()) - 7, 0):
                ship = release
                while not is_working_day(ship, days_per_week):
                    ship -= 1
                for cdc, qty in runs:
                    eta = ship + lead[cdc]
                    if eta >= 0:
                        rows.append((date_at(ship).date(), sku, plant, cdc, qty, date_at(eta).date()))
    columns = ["ship_date", "sku_id", "from_site", "to_site", "qty", "eta"]
    shipments = pd.DataFrame(sorted(rows), columns=columns)
    shipments.insert(0, "shipment_id", [f"SH_{i:06d}" for i in range(1, len(shipments) + 1)])
    return shipments[["shipment_id", "sku_id", "from_site", "to_site", "qty", "ship_date", "eta"]]


def horizon_arrivals(shipments, schedule, orders, skus, lead_days):
    """{(sku, cdc): units arriving on each horizon day}."""
    mode = {s.sku_id: VERTICALS[s.vertical]["mode"] for s in skus.itertuples()}
    due = [(r.sku_id, r.to_site, day_offset(pd.Timestamp(r.eta)), r.qty) for r in shipments.itertuples()]
    due += [(r.sku_id, r.to_site,
             day_offset(r.slot_end.normalize()) + lead_days[r.plant_id, r.to_site, mode[r.sku_id]], r.qty)
            for r in schedule.itertuples()]
    due += [(r.item_id, r.to_site, day_offset(pd.Timestamp(r.due_date)), r.qty)
            for r in orders[(orders.item_type == "sku") & (orders.status != "received")].itertuples()]
    arrivals = {}
    for sku, cdc, day, qty in due:
        if day < HORIZON_DAYS:
            arrivals.setdefault((sku, cdc), np.zeros(HORIZON_DAYS))[day] += qty
    return arrivals


def build_upstream_inventory(rng, skus, demand_per_day, arrivals):
    """CDC stock: just enough for the plan to hold, plus a seeded buffer that is sometimes slightly negative."""
    rows = []
    elapsed = np.arange(1, HORIZON_DAYS + 1)
    for sku in skus.itertuples():
        fresh = VERTICALS[sku.vertical]["mode"] == "chilled"
        max_buffer_days = sku.shelf_life_days * FRESH_BUFFER_SHELF_SHARE if fresh else AMBIENT_BUFFER_DAYS
        for geo in GEOS:
            cdc, daily = f"CDC_{geo}", demand_per_day[sku.sku_id, geo]
            arrived = np.cumsum(arrivals.get((sku.sku_id, cdc), np.zeros(HORIZON_DAYS)))
            needed = math.ceil(max(0.0, (daily * elapsed - arrived).max()))
            buffer = rng.uniform(*BUFFER_FACTOR) * max_buffer_days * daily
            rows.append((AS_OF.date(), sku.sku_id, cdc, max(0, round_half_up(needed + buffer))))
    return pd.DataFrame(rows, columns=["as_of", "sku_id", "site_id", "on_hand"])


def capacity_tables(rng, skus, lanes, demand):
    demand_per_day = cdc_demand(demand)
    suppliers = build_suppliers(rng, "CP", "contract_packer", APPROVED_PACKERS_PER_GEO, UNAPPROVED_PACKERS_PER_GEO)
    items, shares = build_supplier_items(rng, skus, suppliers, demand_per_day)
    orders = build_purchase_orders(rng, skus, suppliers, items, shares, demand_per_day)
    plants = plant_items(skus, demand_per_day, shares)
    lines, line_rates, schedule = build_production(rng, plants)
    lead_days = lane_lead_days(lanes)
    shipments = build_shipments(plants, lead_days)
    arrivals = horizon_arrivals(shipments, schedule, orders, skus, lead_days)
    return {
        "production_lines": lines, "line_rates": line_rates, "production_schedule": schedule,
        "shipments": shipments,
        "upstream_inventory": build_upstream_inventory(rng, skus, demand_per_day, arrivals),
        "suppliers": suppliers, "supplier_items": items, "purchase_orders": orders,
    }


def build_bom(rng, skus):
    """materials and bom. Shared materials have one price, so ingredient quantities come from each SKU's budget."""
    materials, bom = {}, []

    def add_material(vertical, kind, number, unit_cost):
        material_id = f"MAT_{VERTICALS[vertical]['prefix']}_{kind}{number:02d}"
        if kind == "I":
            shelf = INGREDIENT_SHELF_DAYS[VERTICALS[vertical]["mode"]]
        else:
            shelf = PACKAGING_SHELF_DAYS
        materials[material_id] = {
            "material_id": material_id, "material_type": "ingredient" if kind == "I" else "packaging",
            "unit": "kg" if kind == "I" else "each", "unit_cost": round(float(unit_cost), 4),
            "shelf_life_days": int(rng.integers(*shelf, endpoint=True))}
        return material_id

    for vertical in VERTICALS:
        ingredients = [add_material(vertical, "I", n, rng.uniform(*INGREDIENT_PRICE_PER_KG[vertical]))
                       for n in range(1, SHARED_INGREDIENTS + 1)]
        cases = [add_material(vertical, "P", n, rng.uniform(*CASE_COST)) for n in range(1, SHARED_CASES + 1)]
        for number, sku in enumerate(skus[skus.vertical == vertical].itertuples(), start=SHARED_CASES + 1):
            printed = add_material(vertical, "P", number, sku.unit_cost * rng.uniform(*PRINTED_PACK_SHARE))
            case = str(rng.choice(cases))
            case_qty = round(1 / UNITS_PER_CASE, 6)
            budget = (sku.unit_cost * rng.uniform(*MATERIAL_COST_SHARE) - materials[printed]["unit_cost"]
                      - case_qty * materials[case]["unit_cost"])
            count = int(rng.integers(*INGREDIENTS_PER_SKU, endpoint=True))
            chosen = sorted(str(i) for i in rng.choice(ingredients, size=count, replace=False))
            weights = rng.uniform(0.5, 1.5, size=count)
            for ingredient, share in zip(chosen, weights / weights.sum()):
                qty = round(float(budget * share / materials[ingredient]["unit_cost"]), 6)
                bom.append((sku.sku_id, ingredient, qty))
            bom += [(sku.sku_id, case, case_qty), (sku.sku_id, printed, 1.0)]
    bom = pd.DataFrame(bom, columns=["sku_id", "material_id", "qty_per_unit"])
    used = set(bom.material_id)
    return pd.DataFrame([m for i, m in materials.items() if i in used]), bom


def material_use(schedule, bom):
    """{(material, plant): units used on each horizon day}. A slot takes its materials on its start day."""
    lines = schedule.merge(bom, on="sku_id")
    lines["day"] = (lines.slot_start.dt.normalize() - FIRST_DAY).dt.days
    lines["used"] = lines.qty * lines.qty_per_unit
    use = {}
    for (material, plant, day), qty in lines.groupby(["material_id", "plant_id", "day"]).used.sum().items():
        use.setdefault((material, plant), np.zeros(HORIZON_DAYS))[day] = qty
    return use


def material_terms(rng, materials, use, suppliers, plant_geo):
    """Who supplies each material to each plant, how long it takes and how often it is ordered."""
    material = {m.material_id: m for m in materials.itertuples()}
    approved = {geo: list(suppliers[(suppliers.geo == geo) & suppliers.approved].supplier_id) for geo in GEOS}
    terms = []
    for plant in sorted({plant for _, plant in use}):
        here = sorted(m for m, p in use if p == plant)
        fresh_plant = plant.startswith("PL_FRESH")
        abroad = set()
        if not fresh_plant:
            abroad = {str(m) for m in rng.choice(here, size=round_half_up(len(here) * IMPORTED_SHARE),
                                                 replace=False)}
        for material_id in here:
            geo = plant_geo[plant]
            if material_id in abroad:
                geo = str(rng.choice([g for g in GEOS if g != geo]))
            fresh = fresh_plant and material[material_id].material_type == "ingredient"
            lead = "fresh" if fresh else "imported" if material_id in abroad else "local"
            interval = (max(1, material[material_id].shelf_life_days // 3) if fresh
                        else int(rng.choice(ORDER_INTERVAL_DAYS)))
            terms.append({"material_id": material_id, "plant": plant, "fresh": fresh,
                          "supplier_id": str(rng.choice(approved[geo])),
                          "lead": int(rng.integers(*MATERIAL_LEAD_DAYS[lead], endpoint=True)),
                          "interval": interval, "unit_cost": material[material_id].unit_cost})
    return terms


def material_item(rng, supplier_id, term, usual_order):
    """A supplier item for one material into one plant. weekly_capacity is set once the orders are known."""
    multiple = max(1, int(usual_order * rng.uniform(*MATERIAL_MULTIPLE_SHARE)))
    return {"supplier_id": supplier_id, "item_id": term["material_id"], "item_type": "material",
            "to_site": term["plant"], "unit_price": round(term["unit_cost"] * rng.uniform(*MATERIAL_MARKUP), 4),
            "moq": multiple * max(1, int(usual_order * rng.uniform(*MATERIAL_MOQ_SHARE) / multiple)),
            "order_multiple": multiple, "lead_time_days": term["lead"], "weekly_capacity": 0}


def due_days(rng, term):
    """Delivery days on the term's cadence, from the start of the order history to the end of the horizon."""
    interval = term["interval"]
    if term["plant"].startswith("PL_FRESH"):
        anchor = int(rng.integers(interval))
    else:
        weekdays = [d for d in range(7) if is_working_day(d, 5)]
        anchor = int(rng.choice(weekdays)) + 7 * int(rng.integers(interval // 7))
    first = -PO_HISTORY_DAYS + (anchor + PO_HISTORY_DAYS) % interval
    return list(range(first, HORIZON_DAYS, interval))


def order_quantities(days, item, use, interval):
    """[(due day, qty)]: past orders replace average use, later ones cover what the schedule will need.

    A delivery is usable from the day after it is due, and covers use until the next one is usable.
    """
    multiple, moq = item["order_multiple"], item["moq"]
    past = [d for d in days if d < 0]
    orders = [(day, max(moq, multiple * rounded_share(use.mean() * interval / multiple, k)))
              for k, day in enumerate(past)]
    ahead = [d for d in days if d >= 0]
    surplus = 0.0
    for day, following in zip(ahead, ahead[1:] + [HORIZON_DAYS]):
        need = use[day + 1:following + 1].sum()
        short = need - surplus
        qty = max(moq, multiple * math.ceil(short / multiple)) if short > 1e-9 else 0
        surplus += qty - need
        if qty:
            orders.append((day, qty))
    return orders


def weekly_peak(orders):
    weeks = {}
    for day, qty in orders:
        week = tuple(date_at(day).isocalendar())[:2]
        weeks[week] = weeks.get(week, 0) + qty
    return max(weeks.values())


def build_material_supply(rng, terms, use, suppliers, plant_geo, first_po_id):
    """supplier_items, purchase_orders and material_inventory rows for materials."""
    items, po_rows, stock_rows = [], [], []
    for term in terms:
        key = (term["material_id"], term["plant"])
        daily = use[key].mean()
        item = material_item(rng, term["supplier_id"], term, daily * term["interval"])
        days = due_days(rng, term)
        orders = order_quantities(days, item, use[key], term["interval"])
        item["weekly_capacity"] = math.ceil(weekly_peak(orders) * rng.uniform(*MATERIAL_CAPACITY_ROOM))
        items.append(item)
        for day, qty in orders:
            due = date_at(day)
            ordered = due - pd.Timedelta(days=term["lead"])
            po_rows.append((ordered.date(), item["supplier_id"], item["item_id"], "material", item["to_site"],
                            due.date(), qty, item["unit_price"], order_status(ordered, due)))
        first_usable = min(d for d in days if d >= 0) + 1
        buffer = rng.uniform(*MATERIAL_BUFFER_DAYS["fresh" if term["fresh"] else "other"]) * daily
        on_hand = max(0, math.ceil(use[key][:first_usable].sum() + buffer))
        stock_rows.append((AS_OF.date(), term["material_id"], term["plant"], on_hand))
    approved_items = list(zip(terms, items))
    for packer in suppliers[~suppliers.approved].itertuples():
        nearby = [(t, i) for t, i in approved_items if plant_geo[t["plant"]] == packer.geo]
        listed = min(UNAPPROVED_ITEMS_PER_PACKER, len(nearby))
        for n in sorted(rng.choice(len(nearby), size=listed, replace=False)):
            term, approved = nearby[n]
            item = material_item(rng, packer.supplier_id, term, use[term["material_id"], term["plant"]].mean()
                                 * term["interval"])
            item["weekly_capacity"] = max(approved["weekly_capacity"], item["moq"])
            items.append(item)
    stock = pd.DataFrame(stock_rows, columns=["as_of", "material_id", "plant_id", "on_hand"])
    return pd.DataFrame(items), order_table(po_rows, first_po_id), stock


def material_tables(rng, skus, sites, tables):
    """materials, bom and material_inventory, with material rows appended to the three supplier tables."""
    materials, bom = build_bom(rng, skus)
    use = material_use(tables["production_schedule"], bom)
    plant_geo = dict(zip(sites.site_id, sites.geo))
    suppliers = build_suppliers(rng, "MT", "material", APPROVED_MATERIAL_SUPPLIERS_PER_GEO,
                                UNAPPROVED_MATERIAL_SUPPLIERS_PER_GEO)
    terms = material_terms(rng, materials, use, suppliers, plant_geo)
    items, orders, stock = build_material_supply(rng, terms, use, suppliers, plant_geo,
                                                 first_po_id=len(tables["purchase_orders"]) + 1)
    appended = {name: pd.concat([tables[name], rows], ignore_index=True)
                for name, rows in [("suppliers", suppliers), ("supplier_items", items),
                                   ("purchase_orders", orders)]}
    return appended | {"materials": materials, "bom": bom, "material_inventory": stock}


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--skus", type=int, default=60)
    ap.add_argument("--out", default="data")
    args = ap.parse_args()

    rng = np.random.default_rng(args.seed)
    out = Path(args.out)
    out.mkdir(exist_ok=True)

    sites = build_sites()
    skus = build_skus(rng, args.skus)
    lanes = build_lanes(rng)
    demand = synthetic_demand(rng, skus)
    tables = {
        "sites": sites, "skus": skus, "lanes": lanes,
        "sourcing": build_sourcing(skus),
        "sku_site_params": build_params(rng, skus, sites),
        "demand_daily": demand,
        "policy_cover": cover_policy(demand, skus, lanes),
    }
    tables["inventory_position"] = inventory_position(rng, tables["policy_cover"])
    tables |= capacity_tables(np.random.default_rng([args.seed, 5]), skus, lanes, demand)
    tables |= material_tables(np.random.default_rng([args.seed, 6]), skus, sites, tables)
    manifest = {"company": COMPANY, "version": VERSION, "seed": args.seed, "skus": args.skus, "files": {}}
    for name, df in tables.items():
        path = out / f"{name}.csv"
        df.to_csv(path, index=False)
        manifest["files"][path.name] = {"rows": len(df), "sha256": sha256(path)}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    for f, meta in manifest["files"].items():
        print(f"{f:28s} {meta['rows']:>10,d} rows")


if __name__ == "__main__":
    main()
