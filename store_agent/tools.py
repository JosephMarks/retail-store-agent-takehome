"""The tool/action layer the agent exposes.

Each tool maps 1:1 to a Store method. The LLM decides *which* action to take;
this layer decides *what the action means*: validation, money math, and the
frozen business rules all live below this line, so a confused model cannot
corrupt the books. Failed calls roll back and return an error the model can
read and recover from.
"""

import json

from .db import cents_to_dollars  # noqa: F401  (re-exported for tests)
from .services import Store, StoreError

_ITEMS_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "properties": {
            "sku": {"type": "string", "description": "Exact SKU, e.g. TEE-BLU-M"},
            "quantity": {"type": "integer", "minimum": 1},
        },
        "required": ["sku", "quantity"],
    },
}

_DATE = {"type": "string", "description": "YYYY-MM-DD. Omit to use today (2026-06-19)."}

TOOLS = [
    {
        "name": "find_products",
        "description": (
            "Search the catalog by free-text name and/or variant filters. Returns "
            "matching products with every variant's SKU, color, size, retail price, "
            "and current stock. ALWAYS use this to resolve what the user said "
            "('a hoodie in medium', 'Canvas Tote') into exact SKUs before ringing up "
            "a sale, quoting, or restocking. If more than one variant matches an "
            "ambiguous request, ask the user rather than guessing. Call with no "
            "arguments to list the entire catalog."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free text, e.g. 'hoodie', 'classic tee', or a SKU"},
                "color": {"type": "string", "description": "Filter variants by color, e.g. 'Blue'"},
                "size": {"type": "string", "description": "Filter variants by size: S/M/L (accepts 'small', 'medium', 'large')"},
                "category": {"type": "string", "enum": ["apparel", "goods"]},
            },
        },
    },
    {
        "name": "find_customers",
        "description": (
            "Look up customers by name or email fragment. Returns customer_id, contact "
            "info, and their order history (order ids, dates, totals). Use before "
            "attaching a sale to a customer or finding an order they want to return."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "price_quote",
        "description": (
            "Price a basket WITHOUT recording a sale. Applies any promotion active on "
            "the given date (lowest price wins, no stacking) and an optional whole-order "
            "discount, with per-unit rounding to the cent (half-up). Also reports whether "
            "stock is sufficient. Use for 'how much would X cost' questions and to check "
            "a price before or after creating a promotion."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "items": _ITEMS_SCHEMA,
                "date": _DATE,
                "order_discount_pct": {"type": "number", "minimum": 0, "maximum": 100},
            },
            "required": ["items"],
        },
    },
    {
        "name": "ring_up_sale",
        "description": (
            "Record a sale at the register: creates the order and its lines, applies any "
            "promotion active on the sale date to each unit price, applies the optional "
            "whole-order discount, and decrements inventory. Fails (recording nothing) if "
            "any line exceeds on-hand stock -- relay the shortage to the user and ask how "
            "to proceed; never oversell. Omit customer_id for a walk-in. Returns a receipt "
            "with per-line paid prices and the order total."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "items": _ITEMS_SCHEMA,
                "date": _DATE,
                "customer_id": {"type": "string", "description": "e.g. C-001. Omit for a walk-in."},
                "payment_method": {
                    "type": "string",
                    "enum": ["cash", "card"],
                    "description": "Defaults to cash if the user didn't specify; note the assumption to them.",
                },
                "order_discount_pct": {
                    "type": "number", "minimum": 0, "maximum": 100,
                    "description": "Whole-order percent discount applied to every line. Default 0.",
                },
            },
            "required": ["items"],
        },
    },
    {
        "name": "get_order",
        "description": (
            "Fetch one order with its lines (including the per-unit price actually paid "
            "after the order-level discount), any returns already recorded against it, and "
            "how many units of each SKU are still returnable. Use before recording a return."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"order_id": {"type": "string", "description": "e.g. O-1006"}},
            "required": ["order_id"],
        },
    },
    {
        "name": "list_orders",
        "description": "List orders, optionally filtered by date range and/or customer, with the paid total of each.",
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD inclusive"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD inclusive"},
                "customer_id": {"type": "string"},
            },
        },
    },
    {
        "name": "record_return",
        "description": (
            "Record a return against an existing order. The refund is ALWAYS the price the "
            "customer actually paid for those units (register price after the order's "
            "whole-order discount) -- never the current or list price. Condition 'good' puts "
            "the units back into sellable stock; 'damaged' does not. Rejects returning more "
            "units than were sold minus what was already returned."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "sku": {"type": "string"},
                "quantity": {"type": "integer", "minimum": 1},
                "condition": {"type": "string", "enum": ["good", "damaged"]},
                "date": _DATE,
            },
            "required": ["order_id", "sku", "quantity", "condition"],
        },
    },
    {
        "name": "create_promotion",
        "description": (
            "Create a percent-off promotion for a product (scope_ref = product_id like "
            "P-HOOD, covering ALL its variants) or a whole category (scope_ref = 'apparel' "
            "or 'goods'). Active on sale dates within [start_date, end_date] inclusive. "
            "Promotions never change past sales; if several apply the lowest price wins "
            "(no stacking). Returns a preview of the discounted prices."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "description": {"type": "string"},
                "percent_off": {"type": "number", "exclusiveMinimum": 0, "maximum": 100},
                "scope_type": {"type": "string", "enum": ["product", "category"]},
                "scope_ref": {"type": "string", "description": "product_id (P-HOOD) or category name"},
                "start_date": {"type": "string", "description": "YYYY-MM-DD inclusive"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD inclusive"},
            },
            "required": ["description", "percent_off", "scope_type", "scope_ref", "start_date", "end_date"],
        },
    },
    {
        "name": "list_promotions",
        "description": "List promotions -- all of them, or only those active on a given date.",
        "input_schema": {
            "type": "object",
            "properties": {"active_on": {"type": "string", "description": "YYYY-MM-DD"}},
        },
    },
    {
        "name": "get_restock_recommendations",
        "description": (
            "List every SKU at or below its reorder point, each with its recommended "
            "reorder quantity and the correct supplier under the store's rule: the "
            "LOWEST-cost supplier able to deliver within 10 days (cheaper-but-slower "
            "suppliers are shown as excluded, with the reason). Includes a ready-made "
            "purchase_order_plan grouped by supplier -- create one purchase order per "
            "supplier from it."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_suppliers",
        "description": "List suppliers with their full catalogs (product, unit cost, lead time in days).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "create_purchase_order",
        "description": (
            "Create a purchase order (status 'open') to restock SKUs from one supplier. "
            "Accepts a supplier_id (SUP-NW) or name ('Northwind'). Unit costs are locked "
            "from the supplier's catalog; fails if the supplier doesn't carry a product. "
            "Also use this to put a PO on the books that the user says already exists, "
            "so a delivery can be received against it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "supplier": {"type": "string", "description": "supplier_id or name"},
                "items": _ITEMS_SCHEMA,
                "date": _DATE,
            },
            "required": ["supplier", "items"],
        },
    },
    {
        "name": "receive_purchase_order",
        "description": (
            "Receive a delivery against an open purchase order: adds the received units to "
            "on-hand stock and updates the PO status ('partial' until every line is fully "
            "received, then 'received'). Omit receipts to receive everything outstanding; "
            "pass explicit {sku, quantity} receipts for a partial delivery. Over-receiving "
            "beyond what was ordered is rejected."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "po_id": {"type": "string"},
                "receipts": {
                    "type": "array",
                    "items": _ITEMS_SCHEMA["items"],
                    "description": "Omit to receive all outstanding quantities.",
                },
                "date": _DATE,
            },
            "required": ["po_id"],
        },
    },
    {
        "name": "list_purchase_orders",
        "description": "List purchase orders with lines, received vs outstanding quantities, and status. Optionally filter by status.",
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["open", "partial", "received", "cancelled"]},
            },
        },
    },
    {
        "name": "sales_report",
        "description": (
            "Per-product sales economics for a date range, ranked by margin. For each "
            "product: units sold, revenue (dollars actually paid on orders in the period, "
            "after order discounts), refunds issued in the period, revenue kept, margin, "
            "cost of units sold, and any cost reversal from restocked returns. Use for "
            "revenue, profit, margin, and 'top products' questions. 'Last month' = May "
            "2026 (2026-05-01 to 2026-05-31). A period containing restocked returns from "
            "earlier sales can show a negative cost adjustment."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD inclusive"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD inclusive"},
            },
            "required": ["start_date", "end_date"],
        },
    },
    {
        "name": "stockout_report",
        "description": (
            "Which products are about to stock out. A product is flagged if any variant is "
            "at/below its reorder point OR the product has fewer than 14 days of cover "
            "(current on-hand across all variants divided by daily velocity; velocity = "
            "units sold in May 2026 / 30). Returns the flagged list with reasons plus the "
            "full per-product table."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "query",
        "description": (
            "Escape hatch: run ONE read-only SQL SELECT against the store database, for "
            "analytical questions no dedicated tool answers. Writes are impossible. "
            "IMPORTANT: money columns are INTEGER CENTS (suffix _cents); divide by 100. "
            "Prefer v_line_paid for anything involving what customers actually paid.\n"
            "Tables: products(product_id, product_name, category), "
            "skus(sku, product_id, color, size, retail_price_cents), "
            "customers(customer_id, name, email, joined_date), "
            "suppliers(supplier_id, supplier_name), "
            "supplier_catalog(supplier_id, product_id, unit_cost_cents, lead_time_days), "
            "inventory(sku, on_hand_qty, reorder_point, reorder_qty), "
            "orders(order_id, order_date, customer_id NULL=walk-in, order_discount_pct, payment_method), "
            "order_lines(order_id, line_no, sku, quantity, unit_price_cents, paid_unit_cents), "
            "returns(return_id, return_date, order_id, sku, quantity, condition, refund_amount_cents), "
            "promotions(promo_id, description, type, value, scope_type, scope_ref, start_date, end_date), "
            "purchase_orders(po_id, supplier_id, created_date, status), "
            "purchase_order_lines(po_id, line_no, sku, qty_ordered, qty_received, unit_cost_cents), "
            "po_receipts(po_id, sku, quantity, received_date).\n"
            "Views: v_line_paid(order_id, line_no, order_date, customer_id, sku, product_id, "
            "product_name, quantity, unit_price_cents, order_discount_pct, paid_unit_cents, "
            "paid_total_cents) -- per-unit/total actually paid after the order discount; "
            "v_product_cost(product_id, unit_cost_cents) -- the Northwind cost basis."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"sql": {"type": "string"}},
            "required": ["sql"],
        },
    },
]


class ToolExecutor(object):
    """Dispatches validated tool calls to the Store and serializes results."""

    def __init__(self, store):
        self.store = store
        self._handlers = {
            "find_products": lambda a: store.find_products(
                a.get("query"), a.get("color"), a.get("size"), a.get("category")),
            "find_customers": lambda a: store.find_customers(a.get("query")),
            "price_quote": lambda a: store.price_quote(
                a.get("items"), a.get("date"), a.get("order_discount_pct", 0)),
            "ring_up_sale": lambda a: store.ring_up_sale(
                a.get("items"), a.get("date"), a.get("customer_id"),
                a.get("payment_method", "cash"), a.get("order_discount_pct", 0)),
            "get_order": lambda a: store.get_order(a.get("order_id")),
            "list_orders": lambda a: store.list_orders(
                a.get("start_date"), a.get("end_date"), a.get("customer_id")),
            "record_return": lambda a: store.record_return(
                a.get("order_id"), a.get("sku"), a.get("quantity"),
                a.get("condition"), a.get("date")),
            "create_promotion": lambda a: store.create_promotion(
                a.get("description"), a.get("percent_off"), a.get("scope_type"),
                a.get("scope_ref"), a.get("start_date"), a.get("end_date")),
            "list_promotions": lambda a: store.list_promotions(a.get("active_on")),
            "get_restock_recommendations": lambda a: store.restock_recommendations(),
            "list_suppliers": lambda a: store.list_suppliers(),
            "create_purchase_order": lambda a: store.create_purchase_order(
                a.get("supplier"), a.get("items"), a.get("date")),
            "receive_purchase_order": lambda a: store.receive_purchase_order(
                a.get("po_id"), a.get("receipts"), a.get("date")),
            "list_purchase_orders": lambda a: store.list_purchase_orders(a.get("status")),
            "sales_report": lambda a: store.sales_report(
                a.get("start_date"), a.get("end_date")),
            "stockout_report": lambda a: store.stockout_report(),
            "query": lambda a: store.run_query(a.get("sql")),
        }

    def execute(self, name, arguments):
        """Run one tool call. Returns (json_text, is_error). Any failure rolls
        the transaction back so a rejected action leaves no partial state."""
        handler = self._handlers.get(name)
        if handler is None:
            return json.dumps({"error": "unknown tool %r" % name}), True
        try:
            result = handler(arguments or {})
            return json.dumps(result, default=str), False
        except StoreError as exc:
            self.store.conn.rollback()
            return json.dumps({"error": str(exc)}), True
        except Exception as exc:  # defensive: never crash the session on a tool bug
            self.store.conn.rollback()
            return json.dumps({"error": "internal error in %s: %s" % (name, exc)}), True


def make_executor(conn, today=None):
    store = Store(conn, today) if today else Store(conn)
    return ToolExecutor(store)
