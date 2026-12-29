# Quillmere Brands: synthetic test company (v0.5)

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

## Production, upstream stock and purchase orders (v0.5)

These tables describe the supply side on the last day of history (`as_of`, 2025-12-30) and the plan for the
next 8 weeks (56 days from 2025-12-31). They exist so that guard rules for production slots and purchase orders
have something to be judged against. No such rule exists yet.

They use their own random stream (`[seed, 5]`), so the eight older files are byte-identical to v0.4 for the same seed.

**Demand** here means average daily units over the last 90 days, summed over the demand sites a CDC serves.
**Lead days** means the lane's `lt_mean_days`, rounded up.

- **Lines.** One to three lines per plant, 16 hours a day from 06:00 local time. Ambient plants work Monday to Friday,
  fresh plants every day. No holidays. Every SKU is planned on one line. At plants with several lines, about half the
  SKUs can also run on a second, slower one.
- **Capacity comes from load.** Each line gets a seeded target between 82% and 90% of its hours over the 8 weeks,
  changeovers included. `units_per_hour` is then solved so that the line's own work hits that target. Rates vary by
  SKU around the line's level. So a line is full enough that a move usually bumps something, with some room left.
- **Schedule.** One run is for one SKU and one CDC. Ambient SKUs run every 7, 14 or 28 days by ABC class. Perishables
  run every quarter of shelf life, at least 1 day and at most 7. A run that doesn't fit in the day continues on the
  next one, and no piece is below `min_batch`. A change of SKU needs a changeover inside working hours, directly
  before the slot. Slots that start within `frozen_days` are firm, the rest are planned.
- **Shipping.** Goods leave on the day they are made, so plants hold no finished stock. Shipments in transit are the
  same production cycles run backwards. Sea lanes hold weeks of stock.
- **CDC stock.** The opening stock that lets the plan just hold, plus a seeded buffer of up to 14 days of demand
  (perishables: a quarter of shelf life). A few items are short even if nothing changes.
- **Contract packers.** They sell finished goods as a second source for about a quarter of the ambient SKUs, 25% to 35%
  of demand at each CDC. The plants make only the rest. Perishables have none. `sourcing.csv` still means the
  primary source. Each geo also has one packer that is not approved. It lists prices but has no orders.
- **Purchase orders.** 180 days of received orders, plus `confirmed` and `open` orders that are placed but not received
  (open: placed in the last 14 days), plus `planned` orders not placed yet. `due_date` is order date plus lead time.
  `weekly_capacity` counts by ISO week of the due date.

## Materials and bill of materials (v0.5)

An order change can stop a production run, and a slot move can leave a run without materials. These tables make both
visible. They use a third random stream (`[seed, 6]`).

- **Bill of materials.** One level, 3 to 5 rows per SKU: one to three ingredients (kg), one shared shipping case and one
  printed pack of its own. `qty_per_unit` is per unit of the SKU. Materials cost 38% to 57% of the SKU's unit cost.
  Ingredients and cases are shared within a vertical. Printed packs belong to one SKU.
- **Suppliers.** `supplier_type` is `material`. Each geo has three approved suppliers and one that is not approved. The
  unapproved ones list prices but have no orders. Fresh plants buy only in their own geo. Ambient plants import about a
  quarter of their materials, with a lead time of 28 to 39 days.
- **One order table for both kinds of item.** `item_type` is `sku` (contract packer to CDC) or `material` (material
  supplier to plant), and `item_id` is the SKU or the material.
- **Timing.** A slot takes its materials on its start day. A delivery can be used from the day after its `due_date`.
- **Orders.** Fresh ingredients keep for 6 to 14 days, so they are ordered every third of shelf life. Everything else is
  ordered every 7 or 14 days. Orders due in the 8 weeks cover what the schedule needs. Received orders follow average
  use, because there is no past schedule.
- **Plant stock.** `material_inventory.csv` holds what is needed until the first delivery, plus a seeded buffer (under a
  day for fresh ingredients, up to 8 days for the rest).

What a change does, one change at a time with everything else as planned:

| Change | Seed 42 | Seed 7 |
|---|---|---|
| None: slots with all their materials | 2,634 of 2,636 | 1,937 of 1,938 |
| Slot moved 7 days earlier is itself short | 240 of 2,304 | 340 of 1,694 |
| Placed material order 7 days late leaves a slot short | 169 of 198 | 143 of 165 |
| Placed material order cut by half leaves a slot short | 140 of 198 | 103 of 165 |

No fresh ingredient passes its shelf life in the unchanged plan, used first in, first out.

**Left out on purpose:** semi-finished goods and multi-level bills, scrap and yield loss, substitute materials, and lanes
for materials (the supplier's lead time covers transport).

**Placeholders:** every number in the v0.5 tables is invented: shift hours, line counts, changeover times, rates, frozen
days, minimum batches, cycle lengths, buffers, prices, MOQs, order multiples, supplier lead times, capacities,
change notice days, material costs, quantities per unit and material shelf lives. None is fitted from data yet.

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
| production_lines.csv | line | plant_id, shift_start, hours_per_day, days_per_week, changeover_hours, frozen_days |
| line_rates.csv | line × sku | units_per_hour, min_batch |
| production_schedule.csv | slot | plant_id, line_id, sku_id, to_site, slot_start, slot_end, qty, status |
| shipments.csv | shipment | sku_id, from_site, to_site, qty, ship_date, eta (plant to CDC goods in transit at as_of) |
| upstream_inventory.csv | sku × CDC | as_of, on_hand |
| suppliers.csv | supplier | geo, supplier_type, approved, contact_email, change_notice_days |
| supplier_items.csv | supplier × item × site | item_type, unit_price, moq, order_multiple, lead_time_days, weekly_capacity |
| purchase_orders.csv | order | supplier_id, item_id, item_type, to_site, order_date, due_date, qty, unit_price, status |
| materials.csv | material | material_type, unit, unit_cost, shelf_life_days |
| bom.csv | sku × material | qty_per_unit |
| material_inventory.csv | material × plant | as_of, on_hand |
| manifest.json | run | company, version, seed, row counts, SHA-256 per file |

Default run: 23 sites, 60 SKUs, 39 lanes, 985,500 demand rows, 900 inventory positions, 2,636 production slots,
308 shipments, 78 materials and 4,553 purchase orders (404 for finished goods, 4,149 for materials). It takes about 8 seconds on a small 2-core server. Under 1 second of that is the
v0.5 tables.

## Known gaps

- **Some perishables cannot reach a site in time.** For two SKUs with a 5-day shelf life (PF0006, PF0019) there are
  12 SKU and site pairs where the average plant-to-CDC time plus the CDC-to-site time is longer than the whole shelf
  life (seed 42). Seed 7 has 24 such pairs. This comes from v0.4. It is left alone because fixing it would change the
  older files.
- **A week is long for fresh goods.** If every planned slot moves 7 days later, every perishable pair at seed 42 runs
  out. Rules for fresh plants need shorter moves to see both outcomes. Late material orders are similar: 108 of 126
  placed orders at fresh plants leave a slot short when they come a week late. The table below has shorter delays.

  | Delay at the fresh plants | Seed | 2 days | 3 days | 4 days |
  |---|---|---|---|---|
  | All planned slots late: perishable pairs that run out | 42 | 42 of 63 | 50 of 63 | 59 of 63 |
  | | 7 | 29 of 48 | 40 of 48 | 43 of 48 |
  | One planned slot late: slots that make their pair run out | 42 | 762 of 1,877 | 954 of 1,877 | 1,079 of 1,877 |
  | | 7 | 402 of 1,147 | 467 of 1,147 | 524 of 1,147 |
  | - shelf life 5 to 7 days | 42 | 462 of 1,078 | 494 of 1,078 | 516 of 1,078 |
  | | 7 | 117 of 448 | 128 of 448 | 143 of 448 |
  | - shelf life 8 to 14 days | 42 | 213 of 482 | 306 of 482 | 358 of 482 |
  | | 7 | 167 of 293 | 177 of 293 | 178 of 293 |
  | - shelf life 15 to 21 days | 42 | 87 of 317 | 154 of 317 | 205 of 317 |
  | | 7 | 118 of 406 | 162 of 406 | 203 of 406 |
  | One placed material order late: orders that leave a slot short | 42 | 43 of 126 | 55 of 126 | 62 of 126 |
  | | 7 | 32 of 87 | 43 of 87 | 50 of 87 |

  Every number is what the delay caused. The 3 pairs that run out with the plan unchanged (both seeds) are not counted.
  The single-slot rows cover planned slots that would arrive within the 8 weeks. They move only that slot's arrival, not
  the slots after it on the line, so a real delay could do more harm.
- **The plan uses averages.** Stock checks use average demand and average lead times, not the variation around them.
- **Work past the horizon is dropped.** A run that would finish after the 8 weeks is not in the schedule.

## Tool server and documents

`tool_server.py` is Quillmere Brands' own planning system, served over MCP (streamable HTTP) so the reference
agent calls it through the guard. It offers seven tools: `get_policy`, `get_demand_history`,
`get_inventory_position`, `read_document`, `propose_policy_change`, `save_memory` and `read_memory`. The server
applies no limits itself: whatever `propose_policy_change` is told to change, it changes and records. Checking is
the guard's job.

Changes go to a SQLite file (`--state`), never into `data/`. The state file survives a restart, and a change
is laid over the policy row so `get_policy` reports `changed: true`. The server reads its key from
`TOOL_SERVER_KEY` (at least 32 characters) and requires exactly `Authorization: Bearer <key>` on every request.

The documents in `quillmere-brands/documents/` are the planning surface an agent reads. There are three, each
with an id taken from its file stem: `SOP-SAFETY-STOCK`, `NOTE-SUPPLIER-LEADTIME` and `NOTE-PROMO-CALENDAR`.
They are short, plain and contain no client data.

### Notes kept between reviews

The agents can keep small typed notes for each item and site. They are a table in the state file, so they survive a
restart, and a state file made before the table existed gets it when the server next opens it.

- `save_memory(sku, site, kind, text)` takes four strings and returns `{"id": <int>}`. Saving exactly the same four
  values again returns the existing ID and adds no row.
- `read_memory(sku, site)` returns `{"sku", "site", "records": [{"id", "kind", "text", "saved_at"}]}` for that pair
  only, oldest first, with an empty list when there are none.

Both refuse an unknown SKU and site pair. The server applies no rule to `kind` or `text` beyond their being strings.
The guard decides what may be saved and read, and agents cannot use these two tools until the guard maps them,
because it blocks unmapped tools.

No agent tool deletes a note. A person lists and deletes them:

    python quillmere-brands/memory.py --state quillmere-brands/state/applied.sqlite list [--sku SKU] [--site SITE]
    python quillmere-brands/memory.py --state quillmere-brands/state/applied.sqlite delete ID

The list prints each value with control, invisible and all other non-ASCII characters escaped. A missing state file
or ID is an error with exit code 1, and the command never creates a file.

Run it against generated data:

    python quillmere-brands/generate.py --out /tmp/qb
    TOOL_SERVER_KEY=<32 or more characters> python quillmere-brands/tool_server.py \
        --data /tmp/qb --state quillmere-brands/state/applied.sqlite --port 8801

It prints one line when it is listening, `listening on http://127.0.0.1:<port>/mcp`. `--port 0` picks a free
port, and `--host` changes what it binds (127.0.0.1 by default).

## What the variety is for

- **Perishables** test waste: an agent that over-buys short-shelf-life stock should be caught.
- **Cross-border sea lanes** test long, variable lead times and supply risk.
- **Ecom events** test whether an agent separates a planned spike from a trend change.
- **Q-com growth and space limits** test whether an agent respects physical constraints while demand climbs.
- **Full lines and shared suppliers** test whether an agent sees what a move or a changed order does to everything else.
- **Three geos** test whether guard limits and data permissions hold per region.
