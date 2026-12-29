"""Materials, the bill of materials and their supply, checked from the CSVs alone.

Balance rule used everywhere: per material and plant, opening stock plus deliveries usable by the slot's
start day (the day after they are due) minus the use of every slot up to and including it, in slot_start
order. A slot is short if any of its materials is below zero right after it.
"""
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from seeded_data import SEEDS

AS_OF = pd.Timestamp("2025-12-30")
FIRST_DAY = AS_OF + pd.Timedelta(days=1)
HORIZON = 56
COLUMNS = {
    "materials": "material_id material_type unit unit_cost shelf_life_days",
    "bom": "sku_id material_id qty_per_unit",
    "material_inventory": "as_of material_id plant_id on_hand",
}


def day_of(dates):
    return (dates.dt.normalize() - FIRST_DAY).dt.days


def load(out):
    d = SimpleNamespace(**{name: pd.read_csv(out / f"{name}.csv")
                           for name in [*COLUMNS, "skus", "sites", "sourcing", "suppliers", "supplier_items",
                                        "purchase_orders", "production_schedule"]})
    d.material = d.materials.set_index("material_id")
    slots = d.production_schedule
    slots["slot_start"] = pd.to_datetime(slots.slot_start)
    slots["day"] = day_of(slots.slot_start)
    d.slot = slots.set_index("slot_id")
    po = d.purchase_orders[d.purchase_orders.item_type == "material"].copy()
    po["due_day"] = day_of(pd.to_datetime(po.due_date))
    d.orders = po
    use = slots.merge(d.bom, on="sku_id")
    use["used"] = use.qty * use.qty_per_unit
    d.use = use.sort_values(["slot_start", "slot_id"])
    return d


@pytest.fixture(scope="module", params=SEEDS, ids=lambda s: f"seed{s}")
def data(request, outputs):
    return load(outputs[request.param])


# --- Tables and references ---------------------------------------------------------------------------------------

def test_columns_keys_and_values(data):
    keys = {"materials": ["material_id"], "bom": ["sku_id", "material_id"],
            "material_inventory": ["material_id", "plant_id"]}
    for name, columns in COLUMNS.items():
        table = getattr(data, name)
        assert list(table.columns) == columns.split(), name
        assert len(table) and not table.isna().any().any() and not table.duplicated(keys[name]).any(), name
    assert (data.materials.unit_cost > 0).all() and (data.bom.qty_per_unit > 0).all()
    assert (data.material_inventory.on_hand >= 0).all()
    assert (data.material_inventory.as_of == str(AS_OF.date())).all()
    m = data.materials
    assert set(m.material_type) == {"ingredient", "packaging"}
    assert (m.unit == np.where(m.material_type == "ingredient", "kg", "each")).all()
    packaging = m[m.material_type == "packaging"]
    assert packaging.shelf_life_days.between(365, 730).all()
    ingredients = m[m.material_type == "ingredient"]
    fresh = ingredients.material_id.str.startswith("MAT_PF_")
    assert ingredients[fresh].shelf_life_days.between(6, 14).all()
    assert ingredients[~fresh].shelf_life_days.between(180, 540).all()


def test_bill_of_materials(data):
    bom = data.bom.join(data.material, on="material_id")
    assert set(data.bom.sku_id) == set(data.skus.sku_id)
    assert set(data.bom.material_id) == set(data.materials.material_id), "unused or unknown material"
    assert bom.groupby("sku_id").size().between(3, 5).all()
    assert (bom.groupby("sku_id").material_type.nunique() == 2).all()
    users = data.bom.groupby("material_id").sku_id.nunique()
    vertical = data.bom.join(data.skus.set_index("sku_id").vertical, on="sku_id")
    for name, rows in vertical.groupby("vertical"):
        used_by = users[rows.material_id.unique()]
        assert (used_by > 1).any() and (used_by == 1).any(), name
    cost = (bom.qty_per_unit * bom.unit_cost).groupby(bom.sku_id).sum()
    share = cost / data.skus.set_index("sku_id").unit_cost[cost.index]
    assert share.between(0.35, 0.60).all(), share.describe()


def test_every_used_material_has_a_supplier_item_and_stock(data):
    used = set(zip(data.use.material_id, data.use.plant_id))
    stock = set(zip(data.material_inventory.material_id, data.material_inventory.plant_id))
    assert stock == used
    suppliers = data.suppliers.set_index("supplier_id")
    items = data.supplier_items[data.supplier_items.item_type == "material"].join(suppliers, on="supplier_id")
    assert (items.supplier_type == "material").all()
    approved = items[items.approved]
    assert not approved.duplicated(["item_id", "to_site"]).any()
    assert set(zip(approved.item_id, approved.to_site)) == used
    unapproved = items[~items.approved]
    assert len(unapproved) and set(zip(unapproved.item_id, unapproved.to_site)) <= used
    assert not set(data.orders.supplier_id) & set(unapproved.supplier_id)


def test_material_suppliers_and_their_terms(data):
    s = data.suppliers[data.suppliers.supplier_type == "material"]
    assert s.supplier_id.str.match(r"^MT_(UK|IN|US)_\d\d$").all() and s.contact_email.str.endswith(".example").all()
    assert (s.groupby("geo").approved.sum() == 3).all() and ((~s.approved).groupby(s.geo).sum() == 1).all()
    geo = s.set_index("supplier_id").geo
    plant_geo = data.sites.set_index("site_id").geo
    items = data.supplier_items[data.supplier_items.item_type == "material"].copy()
    items = items[items.supplier_id.isin(s[s.approved].supplier_id)]
    imported = geo[items.supplier_id].to_numpy() != plant_geo[items.to_site].to_numpy()
    fresh_plant = items.to_site.str.startswith("PL_FRESH")
    ingredient = (data.material.material_type[items.item_id] == "ingredient").to_numpy()
    assert not (imported & fresh_plant).any()
    for plant in items.to_site[~fresh_plant].unique():
        assert 0.15 <= imported[items.to_site == plant].mean() <= 0.35, plant
    assert items[fresh_plant & ingredient].lead_time_days.between(2, 6).all()
    assert items[imported].lead_time_days.between(28, 39).all()
    assert items[~imported & ~(fresh_plant & ingredient)].lead_time_days.between(7, 18).all()
    price = items.unit_price / data.material.unit_cost[items.item_id].to_numpy()
    assert price.between(0.999, 1.081).all()


def test_material_orders_are_below_usual_moq_and_on_weekdays_for_ambient_plants(data):
    items = data.supplier_items[data.supplier_items.item_type == "material"]
    ambient = data.orders[~data.orders.to_site.str.startswith("PL_FRESH")]
    assert (pd.to_datetime(ambient.due_date).dt.day_of_week < 5).all()
    typical = data.orders.groupby(["supplier_id", "item_id", "to_site"]).qty.median()
    ordered = items.set_index(["supplier_id", "item_id", "to_site"]).loc[typical.index]
    assert (ordered.moq <= typical).all()
    assert set(data.orders.status) == {"received", "confirmed", "open", "planned"}


def test_weekly_capacity_has_some_room_over_the_busiest_week(data):
    items = data.supplier_items[data.supplier_items.item_type == "material"]
    capacity = items.set_index(["supplier_id", "item_id", "to_site"]).weekly_capacity
    week = pd.to_datetime(data.orders.due_date).dt.strftime("%G-%V").rename("week")
    peak = data.orders.groupby(["supplier_id", "item_id", "to_site", week]).qty.sum().groupby(level=[0, 1, 2]).max()
    room = capacity[peak.index] / peak
    assert (room >= 1.1 - 1e-9).all() and (capacity[peak.index] <= np.ceil(peak * 1.5)).all(), room.describe()


# --- Can the plan be made? -----------------------------------------------------------------------------------------

def deliveries(orders):
    """{(material, plant): units becoming usable on each horizon day} from orders that are not yet received."""
    coming = {}
    for r in orders[orders.status != "received"].itertuples():
        usable = r.due_day + 1
        if usable < HORIZON:
            coming.setdefault((r.item_id, r.to_site), np.zeros(HORIZON))[usable] += r.qty
    return coming


def opening_stock(data):
    s = data.material_inventory
    return dict(zip(zip(s.material_id, s.plant_id), s.on_hand))


def short_slots(use, stock, coming):
    """Slot ids short of at least one material. `use` is sorted by slot_start, then slot_id."""
    short = set()
    for key, rows in use.groupby(["material_id", "plant_id"], sort=False):
        arrived = np.cumsum(coming.get(key, np.zeros(HORIZON)))
        balance = stock[key] + arrived[rows.day] - rows.used.cumsum().to_numpy()
        short.update(rows.slot_id[balance < -1e-6])
    return short


def is_fresh(plant):
    return plant.startswith("PL_FRESH")


def report(name, hits):
    """hits: [(plant, hit)]. Prints the totals and asserts that some but not all are hit."""
    total = sum(hit for _, hit in hits)
    split = {kind: f"{sum(h for p, h in hits if is_fresh(p) == fresh)}/{sum(is_fresh(p) == fresh for p, _ in hits)}"
             for kind, fresh in [("fresh", True), ("ambient", False)]}
    print(f"{name}: {total}/{len(hits)} {split}")
    assert 0 < total < len(hits), name


def test_unchanged_plan_has_its_materials(data):
    short = short_slots(data.use, opening_stock(data), deliveries(data.orders))
    slots = len(data.production_schedule)
    print(f"slots with all materials: {slots - len(short)}/{slots} ({1 - len(short) / slots:.1%})")
    assert len(short) <= 0.05 * slots


def pulled_forward_hits(data, days=7):
    """[(plant, short)] for every slot that can start `days` earlier, moving that slot alone."""
    stock, coming = opening_stock(data), deliveries(data.orders)
    by_key = {key: rows for key, rows in data.use.groupby(["material_id", "plant_id"])}
    short = set()
    for key, rows in by_key.items():
        arrived = np.cumsum(coming.get(key, np.zeros(HORIZON)))
        start = rows.slot_start.to_numpy()
        ids, used = rows.slot_id.to_numpy(), rows.used.to_numpy()
        for i in np.flatnonzero(rows.day.to_numpy() >= days):
            moved = start[i] - np.timedelta64(days, "D")
            before = (start < moved) | ((start == moved) & (ids < ids[i]))
            before[i] = False
            if stock[key] + arrived[rows.day.iloc[i] - days] - used[before].sum() - used[i] < -1e-6:
                short.add(ids[i])
    movable = data.production_schedule[data.production_schedule.day >= days]
    return [(r.plant_id, r.slot_id in short) for r in movable.itertuples()]


def test_pulling_a_slot_a_week_earlier_leaves_some_short(data):
    report("slot 7 days earlier is short", pulled_forward_hits(data))


def disrupted_order_hits(data, change, at=lambda plant: True):
    """{po_id: (plant, any slot newly short)} for every placed material order, changing that order alone.

    `at` picks the plants whose orders are tried.
    """
    stock = opening_stock(data)
    base = short_slots(data.use, stock, deliveries(data.orders))
    by_key = {key: rows for key, rows in data.use.groupby(["material_id", "plant_id"], sort=False)}
    orders = {key: rows for key, rows in data.orders.groupby(["item_id", "to_site"])}
    hits = {}
    placed = data.orders[data.orders.status.isin(["confirmed", "open"]) & data.orders.to_site.map(at)]
    for r in placed.itertuples():
        key = (r.item_id, r.to_site)
        changed = orders[key].copy()
        change(changed, r.Index)
        hits[r.po_id] = (r.to_site, bool(short_slots(by_key[key], stock, deliveries(changed)) - base))
    return hits


def delay_by(days):
    def change(orders, row):
        orders.loc[row, "due_day"] += days
    return change


def cut_in_half(orders, row):
    orders["qty"] = orders.qty.astype(float)
    orders.loc[row, "qty"] /= 2


def test_delaying_a_placed_order_hurts_some_plans(data):
    report("placed order 7 days late", list(disrupted_order_hits(data, delay_by(7)).values()))


def test_halving_a_placed_order_hurts_some_plans(data):
    report("placed order halved", list(disrupted_order_hits(data, cut_in_half).values()))


def test_short_delays_of_one_placed_order_to_a_fresh_plant(data):
    delays = (2, 3, 4)
    tried = {n: disrupted_order_hits(data, delay_by(n), at=is_fresh) for n in delays}
    hits = {n: {po_id for po_id, (_, short) in orders.items() if short} for n, orders in tried.items()}
    for n in delays:
        print(f"one placed fresh-plant order {n} days late: {len(hits[n])}/{len(tried[n])}")
    for shorter, longer in zip(delays, delays[1:]):
        assert hits[shorter] <= hits[longer], (shorter, longer, sorted(hits[shorter] - hits[longer])[:5])
    assert any(0 < len(hits[n]) < len(tried[n]) for n in delays)


# --- Shelf life ------------------------------------------------------------------------------------------------------

def expired_lots(data):
    """First in, first out for fresh ingredients. Returns (lots that expire with stock left, lots checked)."""
    stock = opening_stock(data)
    fresh = [(m, p) for m, p in stock if is_fresh(p) and data.material.material_type[m] == "ingredient"]
    orders = {key: rows.sort_values(["due_day", "po_id"]) for key, rows in data.orders.groupby(["item_id", "to_site"])}
    uses = {key: rows for key, rows in data.use.groupby(["material_id", "plant_id"], sort=False)}
    expired, checked = [], 0
    for key in fresh:
        shelf = data.material.shelf_life_days[key[0]]
        received = orders[key][orders[key].status == "received"]
        lots, unassigned = [], stock[key]
        for r in received.iloc[::-1].itertuples():  # opening stock is what is left of the newest receipts
            if unassigned <= 0:
                break
            lots.insert(0, [r.due_day + 1, r.due_day + shelf, min(r.qty, unassigned)])
            unassigned -= min(r.qty, unassigned)
        assert unassigned <= 0, (key, "opening stock is older than the order history")
        lots += [[r.due_day + 1, r.due_day + shelf, r.qty]
                 for r in orders[key][orders[key].status != "received"].itertuples()]
        checked += len(lots)
        owed = 0.0
        for day in range(HORIZON):
            need = owed + uses[key].used[uses[key].day == day].sum()
            for lot in lots:
                usable_from, last_day, left = lot
                if usable_from <= day <= last_day:
                    take = min(left, need)
                    lot[2] -= take
                    need -= take
            owed = need
        expired += [(key, lot) for lot in lots if lot[2] > 1e-6 and lot[1] < HORIZON - 1]
    return expired, checked


def test_fresh_ingredients_are_used_within_shelf_life(data):
    expired, checked = expired_lots(data)
    print(f"expired fresh lots: {len(expired)}/{checked}")
    assert checked and not expired, expired[:5]
