# Risk cards: December 2026

One card a day. An agent action on Quillmere Brands, the worst realistic failure (including an attack),
the control that stops it, and the test that proves it.

| Day | Date | Agent action | Worst failure | Control | Test |
|---|---|---|---|---|---|
| 1 | 23 Dec | Agent calls a tool nobody approved, for example `create_purchase_order` | A fake supplier email gets the agent to create or change orders (PO, planned, stock transfer or production), so Quillmere buys, moves or makes the wrong stock | Every tool is reviewed and labelled by effect: read, change, send or delete. A tool that is not mapped and labelled is blocked, with a reason | An unmapped `create_purchase_order` call is blocked and never runs. An unmapped tool that looks like a read is also blocked. A mapped tool is translated correctly |
| 2 | 23 Dec | Agent changes the safety stock of a SKU at a site | The agent raises safety stock far beyond what demand can justify, or cuts it until the item runs out, in one step or through many small changes | Limits come from the item's own demand and lead time. A raise cannot pass the highest demand seen in any window of lead time plus ordering interval. A cut cannot pass the standard safety stock formula. One change per SKU and site in each planning run (monthly). Missing data blocks the change | For any sequence of proposals, the level never moves past the cap or the floor. A second change in the same run is blocked, even after a restart. Text, NaN, fractions and negative values are blocked |
