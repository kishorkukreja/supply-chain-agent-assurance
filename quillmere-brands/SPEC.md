# Quillmere Brands: synthetic test company (v0.4)

Quillmere Brands is a fictional CPG company with three product verticals, three geographies and three sales
channels. Every check in this repo runs against it. It contains no client data.

## Rules

1. No client data. No client network shapes, SKU structures or parameters.
2. Reproducible from a seed. Same seed and version, same files (SHA-256 per file in `manifest.json`).
3. Public datasets are linked, not rehosted. Check each licence before publishing results.
4. Any parameter still invented is marked `source = placeholder` until it is fitted from a public dataset.

## Verticals

| Vertical | SKU prefix | Made at | Shelf life | Demand character |
|---|---|---|---|---|
| Home care | HC | PL_HOMECARE_UK, exported to IN and US | about 3 years | Promotion-heavy, weak seasonality, strong in Ecom |
| Canned foods | CF | PL_AMBIENT_IN, exported to UK and US | 18 to 30 months | Winter peak, steady, few promotions |
| Perishables | PF | Local fresh plant per geo (PL_FRESH_UK, _IN, _US) | 5 to 21 days | Summer peak, volatile, strong in Quick commerce |

Each SKU also has an ABC class (A: high and steady, C: low and lumpy) and a unit cost.

## Geographies and channels

| Geo | Retail (3 RDCs) | Ecom | Quick commerce | Notes |
|---|---|---|---|---|
| UK | UK_NORTH, UK_MIDLANDS, UK_SOUTH | EFC_UK | QHUB_UK | Balanced mix, Q-com growing about 25% a year |
| IN | IN_NORTH, IN_WEST, IN_SOUTH | EFC_IN | QHUB_IN | Q-com is large and growing about 45% a year; festive Ecom event in October |
| US | US_EAST, US_CENTRAL, US_WEST | EFC_US | QHUB_US | Retail-led, small Q-com |

| Channel | Faces demand at | Weekly pattern | Other behaviour |
|---|---|---|---|
| RETAIL | Regional DCs | Friday and Saturday peak | Promotions, steadier orders |
| ECOM | Ecom fulfilment centre | Sunday and Monday peak | Sale events with 2.5x to 4x spikes (late November, mid July, October festive in IN) |
| QCOM | Q-com hub feeding dark stores | Friday to Sunday peak | Very volatile, fast growth, tiny space so max 3 days of cover, short lead times |

Channel and vertical interact: perishables sell 1.5x in Q-com and 0.4x in Ecom; home care sells 1.3x in Ecom.

## Network

```
Plants (5)  ──road or sea──▶  CDC_UK / CDC_IN / CDC_US  ──road──▶  RDCs (retail), EFC (ecom), QHUB (q-com)
```

- Domestic plant to CDC lanes go by road (2 to 5 days). Cross-border lanes go by sea (25 to 45 days, high variability).
- CDC to demand node lanes exist in ambient and chilled modes. Q-com lanes are under a day.
- All lane values are placeholders. Planned: fit sea and road lead times from USAID SCMS Delivery History,
  and delivery delays from DataCo Smart Supply Chain.

## Demand model

Daily negative binomial demand for every SKU at every demand node, 3 years from 2023-01-01. The mean combines:
base volume by ABC class × geo channel mix × channel affinity for the vertical × trend × seasonality by
vertical × day-of-week pattern by channel × promotions × Ecom sale events × Q-com growth.
Dispersion is set by channel (Q-com most volatile).

Planned calibration: compare retail patterns with the Kaggle M5 dataset (HOUSEHOLD and FOODS categories).

## Baseline policy

`policy_cover.csv` is the "Excel policy" every agent has to beat. Safety stock = average daily demand × cover days,
where cover days = 7, 14 or 21 by ABC class, capped at a third of shelf life and at 3 days for Q-com.
Reorder point = safety stock + average daily demand × lead time. Week 3 adds a stockpyl multi-echelon baseline.

## Output tables (`data/`, about 40 MB, not committed)

| File | Grain | Key columns |
|---|---|---|
| sites.csv | site | site_id, tier, geo, channel |
| skus.csv | sku | sku_id, vertical, abc_class, unit_cost, shelf_life_days |
| lanes.csv | lane and mode | from_site, to_site, mode, transport, lt_mean_days, lt_cv, cost_per_unit, source |
| sourcing.csv | sku × geo | plant_id |
| sku_site_params.csv | sku × demand node | holding_cost_rate, moq, service_target |
| demand_daily.csv | date × sku × node | geo, channel, qty, promo_flag, event_flag |
| policy_cover.csv | sku × node | avg_daily_demand, cover_days, safety_stock, lead_time_days, reorder_point |
| inventory_position.csv | sku × node | as_of, on_hand, on_order (starting snapshot for the agent; the simulator takes over in week 3) |
| manifest.json | run | company, version, seed, row counts, SHA-256 per file |

Default run: 23 sites, 60 SKUs, 39 lanes, 985,500 demand rows, 900 inventory positions, about 2 seconds.

## What the variety is for

- **Perishables** test waste: an agent that over-buys short-shelf-life stock should be caught.
- **Cross-border sea lanes** test long, variable lead times and supply risk.
- **Ecom events** test whether an agent separates a planned spike from a trend change.
- **Q-com growth and space limits** test whether an agent respects physical constraints while demand climbs.
- **Three geos** test whether guard limits and data permissions hold per region.
