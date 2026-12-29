"""The capacity, upstream stock and purchase order tables of the generator, checked from the CSVs alone.

Nothing here imports generate.py: demand, lead times, changeovers and the stock projection are recomputed.
"""
import hashlib
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from seeded_data import SEEDS, generate

AS_OF = pd.Timestamp("2025-12-30")
FIRST_DAY = AS_OF + pd.Timedelta(days=1)
HORIZON = 56
SHIFT_START = pd.Timedelta(hours=6)
NEW_TABLES = ["production_lines", "line_rates", "production_schedule", "shipments", "upstream_inventory",
              "suppliers", "supplier_items", "purchase_orders"]
COLUMNS = {
    "production_lines": "plant_id line_id shift_start hours_per_day days_per_week changeover_hours frozen_days",
    "line_rates": "line_id sku_id units_per_hour min_batch",
    "production_schedule": "slot_id plant_id line_id sku_id to_site slot_start slot_end qty status",
    "shipments": "shipment_id sku_id from_site to_site qty ship_date eta",
    "upstream_inventory": "as_of sku_id site_id on_hand",
    "suppliers": "supplier_id geo supplier_type approved contact_email change_notice_days",
    "supplier_items": "supplier_id item_id item_type to_site unit_price moq order_multiple lead_time_days "
                      "weekly_capacity",
    "purchase_orders": "po_id supplier_id item_id item_type to_site order_date due_date qty unit_price status",
}
V04_SHA256_SEED_42 = {
    "demand_daily.csv": "a8948550559a754afa10dfaa13fd60202cbe372d17656e56e6cd7b12ecd32096",
    "inventory_position.csv": "fa70687498163d936f14df4b21159f2682ad670d446cd8cd4f33ef9f799f3033",
    "lanes.csv": "7945c0141b28934752e9357a3c4da09071c048ecd5cd92a8b4c7a9abcce1a23a",
    "policy_cover.csv": "654e0c0e7b96fe6442003d5d42ceff9b59615c00f6bf55068cec1a266e25e70b",
    "sites.csv": "2bb7e74d0c52266f0d1869b1801f21a949df87134616714d7ab44cf98cb3b8bc",
    "sku_site_params.csv": "c35ccfadb07710240f7d915879ee650f47ce9068dcb652b8d34f0afa8d035e6c",
    "skus.csv": "83f3be89c5b5a5d4069882a5a95d31a5d8a0f8bba49335b41e552e87e9a97005",
    "sourcing.csv": "afc6bea32c2e994402e9c089ffe8b21a621ed9605bd34fc0ecd7fdc278b680a6",
}


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(out):
    d = SimpleNamespace(**{name: pd.read_csv(out / f"{name}.csv")
                           for name in NEW_TABLES + ["sites", "skus", "lanes", "sourcing"]})
    d.out = out
    demand = pd.read_csv(out / "demand_daily.csv", usecols=["date", "sku_id", "geo", "qty"])
    recent = demand[demand.date > str((AS_OF - pd.Timedelta(days=90)).date())]
    d.demand = recent.groupby(["sku_id", "geo"]).qty.sum() / 90
    d.demand.index = pd.MultiIndex.from_tuples([(s, f"CDC_{g}") for s, g in d.demand.index])

    for table, names in [("production_schedule", ["slot_start", "slot_end"]), ("shipments", ["ship_date", "eta"]),
                         ("purchase_orders", ["order_date", "due_date"])]:
        for name in names:
            getattr(d, table)[name] = pd.to_datetime(getattr(d, table)[name])
    d.sku = d.skus.set_index("sku_id")
    d.mode = d.sku.vertical.map(lambda v: "chilled" if v == "PERISHABLES" else "ambient")
    lanes = d.lanes[d.lanes.from_site.str.startswith("PL_")]
    d.lead = {(r.from_site, r.to_site, r.mode): int(np.ceil(r.lt_mean_days)) for r in lanes.itertuples(index=False)}
    d.lines = d.production_lines.set_index("line_id")
    return d


@pytest.fixture(scope="module", params=SEEDS, ids=lambda s: f"seed{s}")
def data(request, outputs):
    return load(outputs[request.param])


# --- Reproducibility ---------------------------------------------------------------------------------------------

def test_old_tables_are_byte_identical_to_v04(outputs):
    assert {name: sha256(outputs[42] / name) for name in V04_SHA256_SEED_42} == V04_SHA256_SEED_42


def test_same_seed_same_files_and_other_seed_other_files(outputs, tmp_path):
    again = generate(tmp_path / "data", 42)
    for name in [*NEW_TABLES, "materials", "bom", "material_inventory"]:
        first = sha256(outputs[42] / f"{name}.csv")
        assert sha256(again / f"{name}.csv") == first, name
        assert sha256(outputs[7] / f"{name}.csv") != first, name


# --- Keys and references -----------------------------------------------------------------------------------------

def test_columns_keys_and_no_missing_values(data):
    keys = {"production_lines": ["line_id"], "line_rates": ["line_id", "sku_id"],
            "production_schedule": ["slot_id"], "shipments": ["shipment_id"],
            "upstream_inventory": ["sku_id", "site_id"], "suppliers": ["supplier_id"],
            "supplier_items": ["supplier_id", "item_id", "to_site"], "purchase_orders": ["po_id"]}
    for name in NEW_TABLES:
        table = getattr(data, name)
        assert list(table.columns) == COLUMNS[name].split(), name
        assert len(table) and not table.isna().any().any(), name
        assert not table.duplicated(keys[name]).any(), name
    for name in ["production_schedule", "shipments", "purchase_orders"]:
        assert (getattr(data, name).qty > 0).all(), name
    assert (data.line_rates.units_per_hour > 0).all() and (data.line_rates.min_batch >= 1).all()
    assert (data.upstream_inventory.on_hand >= 0).all()


def test_every_id_exists_and_matches_sourcing(data):
    sites, skus = set(data.sites.site_id), set(data.skus.sku_id)
    cdcs = {s for s in sites if s.startswith("CDC_")}
    made = {(r.plant_id, r.sku_id, f"CDC_{r.geo}") for r in data.sourcing.itertuples()}
    made_at = {(plant, sku) for plant, sku, _ in made}
    slots, ships = data.production_schedule, data.shipments
    assert set(data.production_lines.plant_id) <= sites
    assert {(data.lines.plant_id[r.line_id], r.sku_id) for r in data.line_rates.itertuples()} == made_at
    assert set(zip(slots.line_id, slots.sku_id)) <= set(zip(data.line_rates.line_id, data.line_rates.sku_id))
    assert (data.lines.plant_id[slots.line_id].to_numpy() == slots.plant_id).all()
    assert set(zip(slots.plant_id, slots.sku_id, slots.to_site)) <= made
    assert set(zip(ships.from_site, ships.sku_id, ships.to_site)) <= made
    assert len(data.upstream_inventory) == len(skus) * len(cdcs)
    assert set(data.upstream_inventory.sku_id) == skus and set(data.upstream_inventory.site_id) == cdcs
    assert (data.upstream_inventory.as_of == str(AS_OF.date())).all()
    materials = set(pd.read_csv(data.out / "materials.csv").material_id)
    plants = set(data.sites.site_id[data.sites.tier == "plant"])
    for table in (data.supplier_items, data.purchase_orders):
        assert set(table.item_type) == {"sku", "material"}
        for item_type, ids, to_sites in [("sku", skus, cdcs), ("material", materials, plants)]:
            rows = table[table.item_type == item_type]
            assert set(rows.item_id) <= ids and set(rows.to_site) <= to_sites
        assert set(table.supplier_id) <= set(data.suppliers.supplier_id)


# --- Production ----------------------------------------------------------------------------------------------------

def with_changeovers(data):
    """Slots in line order, with the changeover each one needs and the previous slot's end."""
    s = data.production_schedule.sort_values(["line_id", "slot_start"]).copy()
    by_line = s.groupby("line_id")
    s["previous_end"] = by_line.slot_end.shift()
    changes = s.previous_end.notna() & (by_line.sku_id.shift() != s.sku_id)
    s["changeover"] = pd.to_timedelta(np.where(changes, data.lines.changeover_hours[s.line_id] * 3600, 0), unit="s")
    return s


def test_slots_fit_shifts_days_horizon_and_changeovers(data):
    s = with_changeovers(data)
    day = s.slot_start.dt.normalize()
    shift_start = day + SHIFT_START
    shift_end = shift_start + pd.to_timedelta(data.lines.hours_per_day[s.line_id].to_numpy(), unit="h")
    earliest = s.slot_start - s.changeover
    assert (s.slot_end > s.slot_start).all() and (s.slot_end <= shift_end).all()
    assert (earliest >= shift_start).all(), "changeover starts before the shift"
    assert (s.previous_end.isna() | (earliest >= s.previous_end)).all(), "overlap or missing changeover"
    assert (day >= FIRST_DAY).all() and (day < FIRST_DAY + pd.Timedelta(days=HORIZON)).all()
    assert (day.dt.day_of_week < data.lines.days_per_week[s.line_id].to_numpy()).all()
    frozen_until = FIRST_DAY + pd.to_timedelta(data.lines.frozen_days[s.line_id].to_numpy(), unit="D")
    assert (s.status == np.where(s.slot_start < frozen_until, "firm", "planned")).all()


def test_slot_length_is_quantity_over_rate_and_batches_are_large_enough(data):
    s = data.production_schedule.merge(data.line_rates, on=["line_id", "sku_id"])
    seconds = (s.slot_end - s.slot_start).dt.total_seconds()
    assert (abs(seconds - s.qty / s.units_per_hour * 3600) <= 2).all()
    assert (s.qty >= s.min_batch).all()


def test_line_use_is_high_but_below_capacity(data):
    s = with_changeovers(data)
    busy = (s.slot_end - s.slot_start + s.changeover).dt.total_seconds().groupby(s.line_id).sum() / 3600
    weekdays = pd.date_range(FIRST_DAY, periods=HORIZON).day_of_week
    for line in data.production_lines.itertuples():
        use = busy[line.line_id] / ((weekdays < line.days_per_week).sum() * line.hours_per_day)
        print(f"{line.line_id}: {use:.1%}")
        assert 0.75 <= use <= 0.95, (line.line_id, use)


def test_some_skus_can_run_on_a_second_line(data):
    lines_per_plant = data.production_lines.plant_id.value_counts()
    rates = data.line_rates.assign(plant=data.lines.plant_id[data.line_rates.line_id].to_numpy())
    options = rates.groupby(["plant", "sku_id"]).size()
    for plant, count in lines_per_plant.items():
        if count > 1:
            assert (options[plant] > 1).any() and (options[plant] == 1).any(), plant


def test_perishable_cycles_and_run_sizes(data):
    fresh = data.sku[data.sku.vertical == "PERISHABLES"]
    longest = (fresh.shelf_life_days // 4).clip(1, 7)
    daily = data.demand  # no second source for perishables, so plant demand is all demand
    for r in data.shipments[data.shipments.sku_id.isin(fresh.index)].itertuples():
        d = daily[r.sku_id, r.to_site]
        assert int(d) - 1 <= r.qty <= longest[r.sku_id] * d + 1, (r.sku_id, r.qty, d)
    slots = data.production_schedule[data.production_schedule.sku_id.isin(fresh.index)]
    for (sku, cdc), pair in slots.groupby(["sku_id", "to_site"]):
        assert (pair.qty <= longest[sku] * daily[sku, cdc] + 1).all(), sku
        gaps = pair.slot_start.dt.normalize().sort_values().diff().dt.days.dropna()
        assert gaps.max() <= longest[sku] + 2 and gaps.median() <= longest[sku], (sku, cdc, gaps.max())


def test_shipments_are_in_transit_on_real_lanes(data):
    s = data.shipments
    assert (s.ship_date <= AS_OF).all() and (s.eta > AS_OF).all()
    lead = [data.lead[r.from_site, r.to_site, data.mode[r.sku_id]] for r in s.itertuples()]
    assert ((s.eta - s.ship_date).dt.days == lead).all()


# --- Suppliers and purchase orders ---------------------------------------------------------------------------------

def sku_rows(table):
    return table[table.item_type == "sku"]


def test_suppliers_and_their_items(data):
    assert set(data.suppliers.supplier_type) == {"contract_packer", "material"}
    s = data.suppliers[data.suppliers.supplier_type == "contract_packer"]
    items = sku_rows(data.supplier_items)
    assert s.contact_email.str.endswith(".example").all()
    assert s.change_notice_days.between(3, 14).all()
    assert (s.groupby("geo").approved.sum() == 2).all() and ((~s.approved).groupby(s.geo).sum() == 1).all()
    geo = s.set_index("supplier_id").geo
    assert (items.to_site == "CDC_" + geo[items.supplier_id].to_numpy()).all()
    assert (data.mode[items.item_id] == "ambient").all()
    assert (items.unit_price > data.sku.unit_cost[items.item_id].to_numpy()).all()
    assert (items.moq % items.order_multiple == 0).all() and (items.weekly_capacity >= items.moq).all()
    assert items.lead_time_days.between(14, 35).all()
    approved = items[items.supplier_id.isin(s[s.approved].supplier_id)]
    assert not approved.duplicated(["item_id", "to_site"]).any()
    assert (approved.groupby("item_id").to_site.nunique() == 3).all()
    assert 0.2 <= approved.item_id.nunique() / (data.mode == "ambient").sum() <= 0.3
    unapproved = items[~items.supplier_id.isin(approved.supplier_id)]
    assert len(unapproved) and set(unapproved.item_id) <= set(approved.item_id)
    every = data.suppliers
    assert not set(data.purchase_orders.supplier_id) & set(every[~every.approved].supplier_id)


def test_purchase_orders_follow_their_item_terms(data):
    po = data.purchase_orders.merge(data.supplier_items, on=["supplier_id", "item_id", "to_site"],
                                    suffixes=("", "_item"), validate="many_to_one")
    assert len(po) == len(data.purchase_orders)
    assert (po.qty >= po.moq).all() and (po.qty % po.order_multiple == 0).all()
    assert (po.unit_price == po.unit_price_item).all()
    assert ((po.due_date - po.order_date).dt.days == po.lead_time_days).all()
    assert (sku_rows(po).order_date.dt.day_of_week == 0).all()
    assert (po.due_date > AS_OF - pd.Timedelta(days=180)).all()
    assert (po.due_date[po.order_date > AS_OF] < FIRST_DAY + pd.Timedelta(days=HORIZON)).all()
    expected = np.select([po.due_date <= AS_OF, po.order_date > AS_OF, po.order_date > AS_OF - pd.Timedelta(days=14)],
                         ["received", "planned", "open"], "confirmed")
    assert (po.status == expected).all()
    for _, rows in po.groupby("item_type"):
        assert set(rows.status) == {"received", "confirmed", "open", "planned"}
    week = po.due_date.dt.strftime("%G-%V")
    weekly = po.groupby(["supplier_id", "item_id", "to_site", week]).agg(qty=("qty", "sum"),
                                                                        cap=("weekly_capacity", "first"))
    assert (weekly.qty <= weekly.cap).all()


def test_ordered_items_have_a_due_order_every_cycle_through_the_horizon(data):
    cycle = data.sku.abc_class.map({"A": 7, "B": 14, "C": 28})
    horizon_end = FIRST_DAY + pd.Timedelta(days=HORIZON - 1)
    for (_, item, _), orders in sku_rows(data.purchase_orders).groupby(["supplier_id", "item_id", "to_site"]):
        due = orders.due_date.sort_values()
        assert (due.diff().dt.days.dropna() == cycle[item]).all(), item
        assert horizon_end - pd.Timedelta(days=int(cycle[item])) < due.iloc[-1] <= horizon_end, item


def ordered_share(data):
    """Share of each pair's demand that is bought: ordered quantity over the days those orders cover."""
    cycle = data.sku.abc_class.map({"A": 7, "B": 14, "C": 28})
    totals = sku_rows(data.purchase_orders).groupby(["item_id", "to_site"]).qty.agg(["sum", "count"])
    return {(sku, cdc): row["sum"] / (row["count"] * cycle[sku] * data.demand[sku, cdc])
            for (sku, cdc), row in totals.iterrows()}


def test_plan_plus_purchases_replace_what_is_used(data):
    shares = ordered_share(data)
    assert len(shares) and all(0.2 <= share <= 0.4 for share in shares.values()), shares
    made = pd.concat([data.shipments[["sku_id", "to_site", "qty"]],
                      data.production_schedule[["sku_id", "to_site", "qty"]]]).groupby(["sku_id", "to_site"]).qty.sum()
    plant_of = {(r.sku_id, f"CDC_{r.geo}"): r.plant_id for r in data.sourcing.itertuples()}
    abc_cycle = data.sku.abc_class.map({"A": 7, "B": 14, "C": 28})
    for (sku, cdc), d in data.demand.items():
        mode = data.mode[sku]
        cycle = abc_cycle[sku] if mode == "ambient" else min(7, max(1, data.sku.shelf_life_days[sku] // 4))
        span = HORIZON + data.lead[plant_of[sku, cdc], cdc, mode]
        covered_days = made[sku, cdc] / (d * (1 - shares.get((sku, cdc), 0)))
        assert abs(covered_days - span) <= cycle + 5, (sku, cdc, covered_days, span)


# --- Upstream stock and the daily projection -------------------------------------------------------------------------

def slot_arrival_dates(data):
    """The day each slot's output reaches its CDC, if the slot runs on plan."""
    s = data.production_schedule
    lead = [data.lead[r.plant_id, r.to_site, data.mode[r.sku_id]] for r in s.itertuples()]
    return s.slot_end.dt.normalize() + pd.to_timedelta(lead, unit="D")


def arrivals(data, planned_delay_days=0):
    s = data.production_schedule
    delay = np.where(s.status == "planned", planned_delay_days, 0)
    po = sku_rows(data.purchase_orders)
    po = po[po.status != "received"]
    return pd.concat([
        pd.DataFrame({"sku_id": s.sku_id, "to_site": s.to_site, "qty": s.qty,
                      "date": slot_arrival_dates(data) + pd.to_timedelta(delay, unit="D")}),
        data.shipments.rename(columns={"eta": "date"})[["sku_id", "to_site", "qty", "date"]],
        po.rename(columns={"due_date": "date", "item_id": "sku_id"})[["sku_id", "to_site", "qty", "date"]],
    ])


def pair_stock(data, planned_delay_days=0):
    """{(sku, cdc): CDC stock at the end of each horizon day}."""
    a = arrivals(data, planned_delay_days)
    a["day"] = (a.date - FIRST_DAY).dt.days
    daily_in = a[a.day < HORIZON].groupby(["sku_id", "to_site", "day"]).qty.sum()
    projected = {}
    for r in data.upstream_inventory.itertuples():
        key = (r.sku_id, r.site_id)
        received = daily_in.loc[key].reindex(range(HORIZON), fill_value=0)
        projected[key] = r.on_hand + received.cumsum().to_numpy() - data.demand[key] * np.arange(1, HORIZON + 1)
    return projected


def runs_out(stock):
    return stock.min() < -1e-9


def short_pairs(data, planned_delay_days=0):
    """Pairs whose CDC stock drops below zero on some horizon day."""
    return {key for key, stock in pair_stock(data, planned_delay_days).items() if runs_out(stock)}


def test_every_pair_has_supply_in_the_horizon(data):
    a = arrivals(data)
    supplied = a[a.date < FIRST_DAY + pd.Timedelta(days=HORIZON)]
    assert set(zip(supplied.sku_id, supplied.to_site)) == set(data.demand.index)


def test_perishable_stock_is_younger_than_shelf_life(data):
    for r in data.upstream_inventory.itertuples():
        if data.mode[r.sku_id] == "chilled":
            assert r.on_hand < data.sku.shelf_life_days[r.sku_id] * data.demand[r.sku_id, r.site_id], r


def test_plan_mostly_holds_and_a_week_of_delay_hurts_some_pairs(data):
    pairs = len(data.upstream_inventory)
    base, delayed = short_pairs(data), short_pairs(data, planned_delay_days=7)
    by_vertical = {name: (len({p for p in base if data.sku.vertical[p[0]] == name}),
                          len({p for p in delayed if data.sku.vertical[p[0]] == name}))
                   for name in sorted(data.sku.vertical.unique())}
    print(f"short pairs of {pairs}: plan unchanged {len(base)}, planned slots 7 days late {len(delayed)}; "
          f"(unchanged, late) by vertical {by_vertical}")
    assert len(base) <= 0.1 * pairs
    assert base < delayed
    assert len(delayed) < pairs


# --- Short delays at the fresh plants --------------------------------------------------------------------------------

SHORT_DELAYS = (2, 3, 4)
SHELF_BANDS = ((5, 7), (8, 14), (15, 21))


def planned_fresh_slots(data):
    """Planned slots at the fresh plants, with the horizon day their output arrives on plan."""
    s = data.production_schedule
    s = s.assign(arrival=(slot_arrival_dates(data) - FIRST_DAY).dt.days)
    return s[(s.status == "planned") & s.plant_id.str.startswith("PL_FRESH")]


def single_slot_hits(slots, stock, delay_days):
    """Ids of the slots that make their pair run out when that one slot's output arrives `delay_days` late.

    Only the slot's own arrival moves: knock-on effects on the line are not modelled. `slots` must arrive inside
    the horizon. A pair that already runs out on plan has no hits. A late arrival takes the slot's quantity out
    of the stock from its arrival day until it lands, so only those days can newly drop below zero.
    """
    hits = set()
    for key, rows in slots.groupby(["sku_id", "to_site"]):
        on_plan = stock[key]
        if runs_out(on_plan):
            continue
        for slot_id, arrival, qty in zip(rows.slot_id, rows.arrival, rows.qty):
            if runs_out(on_plan[arrival:arrival + delay_days] - qty):
                hits.add(slot_id)
    return hits


def assert_longer_delays_keep_every_hit(hits):
    for shorter, longer in zip(SHORT_DELAYS, SHORT_DELAYS[1:]):
        assert hits[shorter] <= hits[longer], (shorter, longer, sorted(hits[shorter] - hits[longer])[:5])


def test_short_delays_at_the_fresh_plants(data):
    stock = pair_stock(data)
    fresh_pairs = {key for key in stock if data.mode[key[0]] == "chilled"}
    on_plan = {key for key in fresh_pairs if runs_out(stock[key])}

    # Every planned fresh slot late. Fresh pairs are fed by fresh plants only, so filtering the pairs is enough.
    all_late = {n: (short_pairs(data, planned_delay_days=n) & fresh_pairs) - on_plan for n in SHORT_DELAYS}
    print(f"fresh pairs short on plan: {len(on_plan)}/{len(fresh_pairs)}")
    for n, hits in all_late.items():
        print(f"all planned fresh slots {n} days late: {len(hits)}/{len(fresh_pairs)} pairs newly run out")

    # One planned fresh slot late.
    planned = planned_fresh_slots(data)
    slots = planned[planned.arrival < HORIZON]
    already_short = sum((r.sku_id, r.to_site) in on_plan for r in slots.itertuples())
    print(f"planned fresh slots: {len(planned)}, {len(planned) - len(slots)} left out (arrive after the horizon); "
          f"{already_short} of the other {len(slots)} belong to pairs short on plan")
    shelf = data.sku.shelf_life_days[slots.sku_id].to_numpy()
    bands = {f"{low}-{high}": set(slots.slot_id[(shelf >= low) & (shelf <= high)]) for low, high in SHELF_BANDS}
    assert sum(map(len, bands.values())) == len(slots)
    one_late = {n: single_slot_hits(slots, stock, n) for n in SHORT_DELAYS}
    for n, hits in one_late.items():
        split = {band: f"{len(hits & ids)}/{len(ids)}" for band, ids in bands.items()}
        print(f"one planned fresh slot {n} days late: {len(hits)}/{len(slots)}, by shelf life in days {split}")

    assert_longer_delays_keep_every_hit(all_late)
    assert_longer_delays_keep_every_hit(one_late)
    assert any(0 < len(hits) < len(slots) for hits in one_late.values())
    for n in SHORT_DELAYS:  # delaying every slot includes delaying that one, so its pair must run out too
        hit = slots[slots.slot_id.isin(one_late[n])]
        hit_pairs = set(zip(hit.sku_id, hit.to_site))
        assert hit_pairs <= all_late[n], (n, sorted(hit_pairs - all_late[n])[:5])
