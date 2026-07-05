"""Database construction: load the raw CSV export into the SQLite domain model.

The seed CSVs hold dollars as decimal strings; everything past this boundary is
integer cents. By default the store runs on an in-memory database rebuilt from
the CSVs at startup, so every session starts from the assignment's frozen state
(2026-06-19). Pass a file path to persist state across sessions.
"""

import csv
import os
import sqlite3
from decimal import Decimal, ROUND_HALF_UP

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_PATH = os.path.join(HERE, "schema.sql")
DEFAULT_DATA_DIR = os.path.join(os.path.dirname(HERE), "data")

TODAY = "2026-06-19"  # "today" per the assignment; override with --today


def dollars_to_cents(text):
    """'18.00' -> 1800. Exact; rejects malformed money strings."""
    value = Decimal(text)
    cents = value * 100
    if cents != cents.to_integral_value():
        raise ValueError("money value %r has sub-cent precision" % text)
    return int(cents)


def cents_to_dollars(cents):
    """1800 -> '18.00' (string, so JSON output is unambiguous about currency)."""
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return "%s%d.%02d" % (sign, cents // 100, cents % 100)


def apply_pct_off(cents, pct_off):
    """Apply a percent discount to a cent amount, rounding half-up."""
    exact = Decimal(cents) * (Decimal(100) - Decimal(str(pct_off))) / Decimal(100)
    return int(exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _read_csv(data_dir, name):
    with open(os.path.join(data_dir, name), newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def connect(db_path=None):
    """Open a connection with foreign keys enforced."""
    conn = sqlite3.connect(db_path or ":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def build(conn, data_dir=DEFAULT_DATA_DIR):
    """Create the schema and load the seed CSVs into `conn`."""
    with open(SCHEMA_PATH, encoding="utf-8") as f:
        conn.executescript(f.read())

    products = _read_csv(data_dir, "products.csv")
    seen_products = set()
    for row in products:
        if row["product_id"] not in seen_products:
            seen_products.add(row["product_id"])
            conn.execute(
                "INSERT INTO products (product_id, product_name, category) VALUES (?, ?, ?)",
                (row["product_id"], row["product_name"], row["category"]),
            )
    for row in products:
        conn.execute(
            "INSERT INTO skus (sku, product_id, color, size, retail_price_cents)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                row["sku"],
                row["product_id"],
                row["color"] or None,
                row["size"] or None,
                dollars_to_cents(row["retail_price"]),
            ),
        )

    for row in _read_csv(data_dir, "customers.csv"):
        conn.execute(
            "INSERT INTO customers (customer_id, name, email, joined_date) VALUES (?, ?, ?, ?)",
            (row["customer_id"], row["name"], row["email"], row["joined_date"]),
        )

    for row in _read_csv(data_dir, "suppliers.csv"):
        conn.execute(
            "INSERT INTO suppliers (supplier_id, supplier_name) VALUES (?, ?)",
            (row["supplier_id"], row["supplier_name"]),
        )

    for row in _read_csv(data_dir, "supplier_catalog.csv"):
        conn.execute(
            "INSERT INTO supplier_catalog (supplier_id, product_id, unit_cost_cents, lead_time_days)"
            " VALUES (?, ?, ?, ?)",
            (
                row["supplier_id"],
                row["product_id"],
                dollars_to_cents(row["unit_cost"]),
                int(row["lead_time_days"]),
            ),
        )

    for row in _read_csv(data_dir, "inventory.csv"):
        conn.execute(
            "INSERT INTO inventory (sku, on_hand_qty, reorder_point, reorder_qty)"
            " VALUES (?, ?, ?, ?)",
            (row["sku"], int(row["on_hand_qty"]), int(row["reorder_point"]), int(row["reorder_qty"])),
        )

    order_discounts = {}
    for row in _read_csv(data_dir, "orders.csv"):
        order_discounts[row["order_id"]] = float(row["order_discount_pct"])
        conn.execute(
            "INSERT INTO orders (order_id, order_date, customer_id, order_discount_pct, payment_method)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                row["order_id"],
                row["order_date"],
                row["customer_id"] or None,
                order_discounts[row["order_id"]],
                row["payment_method"],
            ),
        )

    for row in _read_csv(data_dir, "order_lines.csv"):
        unit_price_cents = dollars_to_cents(row["unit_price"])
        conn.execute(
            "INSERT INTO order_lines (order_id, line_no, sku, quantity, unit_price_cents, paid_unit_cents)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                row["order_id"],
                int(row["line_no"]),
                row["sku"],
                int(row["quantity"]),
                unit_price_cents,
                apply_pct_off(unit_price_cents, order_discounts[row["order_id"]]),
            ),
        )

    for row in _read_csv(data_dir, "returns.csv"):
        conn.execute(
            "INSERT INTO returns (return_id, return_date, order_id, sku, quantity, condition, refund_amount_cents)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                row["return_id"],
                row["return_date"],
                row["order_id"],
                row["sku"],
                int(row["quantity"]),
                row["condition"],
                dollars_to_cents(row["refund_amount"]),
            ),
        )

    for row in _read_csv(data_dir, "promotions.csv"):
        conn.execute(
            "INSERT INTO promotions (promo_id, description, type, value, scope_type, scope_ref, start_date, end_date)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["promo_id"],
                row["description"],
                row["type"],
                float(row["value"]),
                row["scope_type"],
                row["scope_ref"],
                row["start_date"],
                row["end_date"],
            ),
        )

    conn.commit()
    return conn


def open_store(db_path=None, data_dir=DEFAULT_DATA_DIR):
    """Connect to the store DB, building it from CSVs if empty/new."""
    conn = connect(db_path)
    has_tables = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='products'"
    ).fetchone()[0]
    if not has_tables:
        build(conn, data_dir)
    return conn
