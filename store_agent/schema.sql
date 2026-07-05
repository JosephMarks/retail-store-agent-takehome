-- Domain model for the retail store agent.
--
-- Design notes:
--   * All money is stored as INTEGER cents. Dollar<->cent conversion happens once,
--     at the CSV boundary, so business math is exact (rounding is explicit, half-up).
--   * A "product" (P-TEE) is the merchandising concept; a "sku" is the sellable unit
--     the cashier scans. Single-unit products (tote, mug) are simply products with one
--     sku whose color/size are NULL -- no special casing anywhere downstream.
--   * purchase_orders / purchase_order_lines are new entities (not in the seed export):
--     the restock workflow needs a document to receive stock against.

PRAGMA foreign_keys = ON;

CREATE TABLE products (
    product_id   TEXT PRIMARY KEY,
    product_name TEXT NOT NULL,
    category     TEXT NOT NULL CHECK (category IN ('apparel', 'goods'))
);

-- Sellable units ("what a cashier actually scans").
CREATE TABLE skus (
    sku                TEXT PRIMARY KEY,
    product_id         TEXT NOT NULL REFERENCES products(product_id),
    color              TEXT,             -- NULL when the product has no variant axes
    size               TEXT,             -- NULL when the product has no variant axes
    retail_price_cents INTEGER NOT NULL CHECK (retail_price_cents >= 0)
);

CREATE TABLE customers (
    customer_id TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    email       TEXT NOT NULL,
    joined_date TEXT NOT NULL             -- YYYY-MM-DD
);

CREATE TABLE suppliers (
    supplier_id   TEXT PRIMARY KEY,
    supplier_name TEXT NOT NULL
);

-- Who sells us what, at what price. A product may have several suppliers.
CREATE TABLE supplier_catalog (
    supplier_id     TEXT NOT NULL REFERENCES suppliers(supplier_id),
    product_id      TEXT NOT NULL REFERENCES products(product_id),
    unit_cost_cents INTEGER NOT NULL CHECK (unit_cost_cents >= 0),
    lead_time_days  INTEGER NOT NULL CHECK (lead_time_days >= 0),
    PRIMARY KEY (supplier_id, product_id)
);

-- Current stock per sellable unit. on_hand_qty can never go negative:
-- sales are blocked by the service layer if stock is insufficient.
CREATE TABLE inventory (
    sku           TEXT PRIMARY KEY REFERENCES skus(sku),
    on_hand_qty   INTEGER NOT NULL CHECK (on_hand_qty >= 0),
    reorder_point INTEGER NOT NULL,
    reorder_qty   INTEGER NOT NULL
);

CREATE TABLE orders (
    order_id           TEXT PRIMARY KEY,
    order_date         TEXT NOT NULL,     -- YYYY-MM-DD
    customer_id        TEXT REFERENCES customers(customer_id),  -- NULL = walk-in
    order_discount_pct REAL NOT NULL DEFAULT 0
                       CHECK (order_discount_pct >= 0 AND order_discount_pct <= 100),
    payment_method     TEXT NOT NULL CHECK (payment_method IN ('cash', 'card'))
);

-- unit_price_cents is the per-unit price charged at the register that day,
-- BEFORE the order-level discount. Any item-level promotion active on the
-- order date is already reflected here (mirrors the seed data convention).
-- paid_unit_cents is the exact per-unit price actually paid after the
-- order-level discount, rounded half-up by the application at sale/load time.
-- Keeping it materialized avoids doing money math with SQLite floating point.
CREATE TABLE order_lines (
    order_id         TEXT NOT NULL REFERENCES orders(order_id),
    line_no          INTEGER NOT NULL,
    sku              TEXT NOT NULL REFERENCES skus(sku),
    quantity         INTEGER NOT NULL CHECK (quantity > 0),
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents >= 0),
    paid_unit_cents  INTEGER NOT NULL CHECK (paid_unit_cents >= 0),
    PRIMARY KEY (order_id, line_no)
);

CREATE TABLE returns (
    return_id           TEXT PRIMARY KEY,
    return_date         TEXT NOT NULL,
    order_id            TEXT NOT NULL REFERENCES orders(order_id),
    sku                 TEXT NOT NULL REFERENCES skus(sku),
    quantity            INTEGER NOT NULL CHECK (quantity > 0),
    condition           TEXT NOT NULL CHECK (condition IN ('good', 'damaged')),
    refund_amount_cents INTEGER NOT NULL CHECK (refund_amount_cents >= 0)
);

CREATE TABLE promotions (
    promo_id    TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    type        TEXT NOT NULL CHECK (type = 'percent_off'),
    value       REAL NOT NULL CHECK (value > 0 AND value <= 100),
    scope_type  TEXT NOT NULL CHECK (scope_type IN ('product', 'category')),
    scope_ref   TEXT NOT NULL,
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    CHECK (start_date <= end_date)
);

-- Restocking documents. Not part of the seed export; created by the agent.
CREATE TABLE purchase_orders (
    po_id        TEXT PRIMARY KEY,
    supplier_id  TEXT NOT NULL REFERENCES suppliers(supplier_id),
    created_date TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('open', 'partial', 'received', 'cancelled'))
);

-- unit_cost_cents is locked in from the supplier catalog at order time.
CREATE TABLE purchase_order_lines (
    po_id             TEXT NOT NULL REFERENCES purchase_orders(po_id),
    line_no           INTEGER NOT NULL,
    sku               TEXT NOT NULL REFERENCES skus(sku),
    qty_ordered       INTEGER NOT NULL CHECK (qty_ordered > 0),
    qty_received      INTEGER NOT NULL DEFAULT 0
                      CHECK (qty_received >= 0 AND qty_received <= qty_ordered),
    unit_cost_cents   INTEGER NOT NULL CHECK (unit_cost_cents >= 0),
    PRIMARY KEY (po_id, line_no)
);

-- Receiving history: one row per (PO, sku) delivery event.
CREATE TABLE po_receipts (
    receipt_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    po_id         TEXT NOT NULL REFERENCES purchase_orders(po_id),
    sku           TEXT NOT NULL REFERENCES skus(sku),
    quantity      INTEGER NOT NULL CHECK (quantity > 0),
    received_date TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Views: expose shared derived facts so the agent's read-only `query` tool
-- cannot get discount proration or cost basis wrong.
-- ---------------------------------------------------------------------------

-- Per order line: the price actually paid per unit (rule 2 -- order discount
-- applied to the register price, rounded to the cent, half-up).
CREATE VIEW v_line_paid AS
SELECT
    ol.order_id,
    ol.line_no,
    o.order_date,
    o.customer_id,
    ol.sku,
    s.product_id,
    p.product_name,
    ol.quantity,
    ol.unit_price_cents,
    o.order_discount_pct,
    ol.paid_unit_cents,
    ol.quantity * ol.paid_unit_cents AS paid_total_cents
FROM order_lines ol
JOIN orders   o ON o.order_id = ol.order_id
JOIN skus     s ON s.sku = ol.sku
JOIN products p ON p.product_id = s.product_id;

-- Northwind Supply cost per product (rule 1: the single per-product cost used
-- everywhere cost is needed).
CREATE VIEW v_product_cost AS
SELECT sc.product_id, sc.unit_cost_cents
FROM supplier_catalog sc
JOIN suppliers su ON su.supplier_id = sc.supplier_id
WHERE su.supplier_name = 'Northwind Supply';
