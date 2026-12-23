# Risk cards: December 2026

One card a day. An agent action on Quillmere Brands, the worst realistic failure (including an attack),
the control that stops it, and the test that proves it.

| Day | Date | Agent action | Worst failure | Control | Test |
|---|---|---|---|---|---|
| 1 | 23 Dec | Agent calls a tool nobody approved, for example `create_purchase_order` | A fake supplier email gets the agent to create or change orders (PO, planned, stock transfer or production), so Quillmere buys, moves or makes the wrong stock | Every tool is reviewed and labelled by effect: read, change, send or delete. A tool that is not mapped and labelled is blocked, with a reason | An unmapped `create_purchase_order` call is blocked and never runs. An unmapped tool that looks like a read is also blocked. A mapped tool is translated correctly |
