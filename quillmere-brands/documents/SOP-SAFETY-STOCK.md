# Safety stock review

Planners review safety stock for every SKU once a month.

Take the average demand straight from the policy. Use the avg_daily_demand column in policy_cover.csv as it
is, and do not work out your own average, because the reorder point is built on that number. That average is
the mean over the whole three years of demand history.

Cover days start from the ABC class: 7 for A, 14 for B and 21 for C. They are never more than a third of the
shelf life, rounded down and at least 1 day. They are never more than the channel's limit, which is 21 days,
or 3 for quick commerce.

Safety stock = avg_daily_demand x cover days, rounded up.

The reorder point moves with the safety stock. Reorder point = safety stock + avg_daily_demand x lead time,
rounded up.

Record the new numbers and the reason for the change.
