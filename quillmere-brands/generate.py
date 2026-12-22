"""Generate Quillmere Brands, a synthetic multi-vertical, multi-geo, multi-channel CPG company.
See SPEC.md for the design. No client data: every value here is invented or drawn from a seeded RNG.

Usage:
    python generate.py                  # seed 42, 60 SKUs, 3 years from 2023-01-01
    python generate.py --seed 7 --skus 90 --out data_seed7
"""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

COMPANY = "Quillmere Brands"
VERSION = "0.4"
START = "2023-01-01"
DAYS = 3 * 365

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
