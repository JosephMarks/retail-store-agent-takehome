# Domain Model

The full DDL is [store_agent/schema.sql](../store_agent/schema.sql) — SQLite,
seeded from `data/*.csv` at startup. This document explains the modeling
decisions.

## Entity–relationship overview

```
products ──< skus ──── inventory (1:1)
   │           │
   │           ├──< order_lines >── orders >── customers (optional: NULL = walk-in)
   │           ├──< returns    >── orders
   │           └──< purchase_order_lines >── purchase_orders >── suppliers
   │                       └──< po_receipts
   ├──< supplier_catalog >── suppliers
   └──? promotions (by scope: product_id or category)
```

## Decisions and why

**Product vs. sellable unit.** The dictionary's key modeling demand: a Classic
Tee is one product sold as six variants, a Canvas Tote is one product sold as
one unit, "without a special case for each." So there are two entities:
`products` (the merchandising concept — name, category; the level at which
promotions and supplier costs operate) and `skus` (the sellable unit the
cashier scans — variant axes and retail price; the level at which inventory,
sales, and returns operate). A single-unit product is simply a product with one
sku whose `color`/`size` are NULL. Nothing downstream branches on it.

**Money is integer cents, everywhere.** Dollars exist only at two boundaries:
the CSV loader and rendered output. All arithmetic in between is exact integer
math; the one rounding operation the business rules allow (round each unit's
discounted price to the cent, half-up) is implemented once, with
`decimal.ROUND_HALF_UP`, and used for both promotion application and
order-discount proration. No floats ever touch a price.

**Prices are captured at sale time.** `order_lines.unit_price_cents` stores the
register price of the day, with any item-level promotion already applied —
exactly the seed data's convention. This makes rule 3 (refund what was actually
paid) and rule 5 (promotions never change past sales) fall out of the schema:
history is immutable facts, and current promotions only affect the price
computation for *new* sales.

**Paid prices are materialized once, then exposed through a view.**
`order_lines.paid_unit_cents` stores the exact per-unit price actually paid
(register price × (1 − order discount), rounded half-up) when seed data is
loaded or a sale is recorded. `v_line_paid` exposes that value and the per-line
total, so refunds, revenue, margin, and the agent's read-only SQL tool all read
the same cents instead of redoing money math in SQLite floating point. A second
view, `v_product_cost`, pins the rule-1 cost basis (the Northwind Supply unit
cost per product).

**Purchase orders are the one net-new entity.** The seed export has no
restocking documents, but the workflows demand them ("a PO … is open and 40
arrived — receive them"). `purchase_orders` → `purchase_order_lines` (with
`qty_ordered` / `qty_received` and the unit cost locked from the supplier
catalog at creation) → `po_receipts` (an append-only receiving log with dates).
Status is derived from receipts: `open` → `partial` → `received`. A PO the user
says exists but isn't on the books is simply created first, then received
against — same data path either way.

**Constraints enforce the invariants the rules imply.** `on_hand_qty >= 0`
(overselling is impossible even if application code slips),
`qty_received <= qty_ordered`, quantities positive, `payment_method`,
`condition`, `category`, and promotion scope/window CHECKed, foreign keys ON.
The service layer gives friendly errors before these fire; the schema is the
backstop.

**What's deliberately *not* modeled.** Returns are order+SKU level (not
line-level) because that's the seed's shape; the service layer allocates
refunds across lines FIFO in the (currently impossible) case of one SKU at two
prices on one order. There's no `order_status`/void concept, no supplier
addresses, no cost history — nothing in the rules or prompts needs them, and
unused structure is a liability in a take-home-sized system.

## Identifier scheme

New rows continue the seed's human-readable sequences deterministically:
orders `O-1016…`, returns `R-2002…`, promotions `PR-002…`, purchase orders
`PO-0001…`. No randomness anywhere — every session replays identically.
