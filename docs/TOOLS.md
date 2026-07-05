# The Tool / Action Layer

Seventeen tools, defined in [store_agent/tools.py](../store_agent/tools.py)
(exact JSON schemas and the descriptions the model sees) and implemented in
[store_agent/services.py](../store_agent/services.py). The contract: **the
model chooses actions; the tools own correctness.** Every dollar amount,
rounding step, and business rule is computed below the tool boundary, and any
rejected action rolls back so failed calls leave no partial state.

## Lookups

| Tool | Parameters | What it does |
|---|---|---|
| `find_products` | `query?, color?, size?, category?` | Fuzzy catalog search ("hoodie", "Canvas Totes", a SKU) → products with every variant's SKU, price, and stock. Handles plurals and size synonyms (medium→M). The agent must resolve SKUs here before acting — and ask the user when a request is ambiguous (e.g. "hoodie in medium" matches Gray and Navy). |
| `find_customers` | `query` | Name/email search → customer ids plus their order history (for "…for Sarah Chen" and "the hoodie she bought"). |
| `get_order` | `order_id` | One order with per-line **paid** prices (after order discount), returns already recorded, and remaining returnable units per SKU. |
| `list_orders` | `start_date?, end_date?, customer_id?` | Order headers with paid totals. |
| `list_suppliers` | — | Suppliers with catalogs (unit cost, lead time). |
| `list_promotions` | `active_on?` | All promotions, or those active on a date. |
| `list_purchase_orders` | `status?` | POs with ordered/received/outstanding per line. |

## Actions (mutate state; validated, transactional)

| Tool | Parameters | Rules enforced |
|---|---|---|
| `ring_up_sale` | `items[{sku,quantity}], date?, customer_id?, payment_method?, order_discount_pct?` | Applies the best active promotion per unit (rule 5) and the order discount with half-up per-unit rounding (rule 2); decrements stock; **rejects the whole sale if any line exceeds on-hand stock**. Walk-in when no customer. Returns a receipt. |
| `record_return` | `order_id, sku, quantity, condition, date?` | Refunds the price **actually paid** on that order (rule 3), never the current price; `good` restocks, `damaged` doesn't; rejects returning more than sold-minus-already-returned. |
| `create_promotion` | `description, percent_off, scope_type, scope_ref, start_date, end_date` | Validates scope (product_id or category) and window; previews discounted prices; never touches past sales (rule 5). |
| `create_purchase_order` | `supplier, items, date?` | Locks unit costs from the supplier's catalog; rejects suppliers that don't carry a product. Accepts supplier id or name. |
| `receive_purchase_order` | `po_id, receipts?, date?` | Adds stock, logs the dated receipt, derives status (`partial`/`received`); rejects over-receiving. Omit `receipts` to receive everything outstanding. |

## Analysis (read-only)

| Tool | Parameters | What it computes |
|---|---|---|
| `price_quote` | `items, date?, order_discount_pct?` | Full pricing (promos + proration) without recording anything; flags insufficient stock. |
| `get_restock_recommendations` | — | SKUs at/below reorder point, each with the **rule-4 supplier** (cheapest with lead time ≤ 10 days; cheaper-but-slower options shown with the exclusion reason) and a ready `purchase_order_plan` grouped by supplier. |
| `sales_report` | `start_date, end_date` | Per-product revenue (dollars actually paid), refunds issued, revenue kept, margin, and cost adjustments per rule 6, ranked by margin. Restocked returns in the period reverse their Northwind cost, so a period containing returns from earlier sales can show a negative cost adjustment. |
| `stockout_report` | — | Rule 7: May-2026 velocity, days of cover on current stock, at/below-reorder-point flags, and the "about to stock out" list with reasons. |
| `query` | `sql` | Escape hatch for long-tail analytics: one read-only `SELECT`, enforced by a SQLite authorizer (writes are impossible, not just discouraged). The description teaches the schema and points at `v_line_paid`, the view that exposes exact materialized paid prices, so ad-hoc SQL can't get proration wrong. |

## Error contract

Failures return `{"error": "..."}` with `is_error: true` and human-readable
specifics ("requested 10, only 4 on hand", "lead time 14d exceeds the 10d
maximum", "only 1 still returnable"), and the transaction is rolled back. The
model is instructed to treat errors as "nothing happened," fix its input or
relay the problem — so a confused model can be *wrong*, but the books can't.
