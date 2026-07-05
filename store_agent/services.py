"""Business logic for the store, implementing DATA_DICTIONARY.md's frozen rules.

Every rule that involves money or judgment lives here, in deterministic code,
so the LLM never does arithmetic. All amounts are integer cents internally;
public return values render money as dollar strings ("54.00").

Rule map (numbers refer to DATA_DICTIONARY.md "Business rules"):
  1. Cost of goods ..................... v_product_cost view / _product_cost()
  2. Order-discount proration .......... _apply_pct_off(), used everywhere a paid price is computed
  3. Refunds = price actually paid ..... record_return()
  4. Supplier selection ................ best_supplier()
  5. Promotion windows / lower wins .... register_price()
  6. Revenue / revenue kept / margin ... sales_report()
  7. Velocity & stock-out .............. stockout_report()
"""

import re
import sqlite3
from datetime import datetime

from . import db
from .db import apply_pct_off as _apply_pct_off
from .db import cents_to_dollars

MAX_LEAD_TIME_DAYS = 10          # rule 4
VELOCITY_WINDOW = ("2026-05-01", "2026-05-31")  # rule 7: May 2026 is the trailing-30-day window
DAYS_OF_COVER_THRESHOLD = 14     # rule 7

_SIZE_SYNONYMS = {
    "s": "S", "small": "S",
    "m": "M", "med": "M", "medium": "M",
    "l": "L", "large": "L",
}


class StoreError(Exception):
    """A business-rule or validation failure, with a message safe to show the model."""


def _check_date(value, label="date"):
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except (ValueError, TypeError):
        raise StoreError("invalid %s %r: expected YYYY-MM-DD" % (label, value))
    return value


def _check_positive_int(value, label):
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise StoreError("%s must be a positive integer, got %r" % (label, value))
    return value


class Store(object):
    """All store operations, bound to one SQLite connection."""

    def __init__(self, conn, today=db.TODAY):
        self.conn = conn
        self.today = today

    # ------------------------------------------------------------------ #
    # lookups                                                            #
    # ------------------------------------------------------------------ #

    def _sku_row(self, sku):
        row = self.conn.execute(
            "SELECT s.sku, s.product_id, s.color, s.size, s.retail_price_cents,"
            "       p.product_name, p.category,"
            "       i.on_hand_qty, i.reorder_point, i.reorder_qty"
            " FROM skus s JOIN products p ON p.product_id = s.product_id"
            " LEFT JOIN inventory i ON i.sku = s.sku"
            " WHERE s.sku = ?",
            (sku,),
        ).fetchone()
        if row is None:
            raise StoreError(
                "unknown SKU %r. Use find_products to look up valid SKUs." % sku
            )
        return row

    def _sku_label(self, row):
        parts = [row["product_name"]]
        variant = ", ".join(x for x in (row["color"], row["size"]) if x)
        if variant:
            parts.append("(%s)" % variant)
        return " ".join(parts)

    def _product_cost(self, product_id):
        """Rule 1: every unit is costed at the Northwind Supply unit cost."""
        row = self.conn.execute(
            "SELECT unit_cost_cents FROM v_product_cost WHERE product_id = ?",
            (product_id,),
        ).fetchone()
        if row is None:
            raise StoreError("no Northwind Supply cost on file for product %r" % product_id)
        return row["unit_cost_cents"]

    def _next_id(self, table, column, prefix, width):
        best = 0
        for (value,) in self.conn.execute("SELECT %s FROM %s" % (column, table)):
            if value and value.startswith(prefix):
                tail = value[len(prefix):]
                if tail.isdigit():
                    best = max(best, int(tail))
        return "%s%0*d" % (prefix, width, best + 1)

    # ------------------------------------------------------------------ #
    # catalog / customer search                                          #
    # ------------------------------------------------------------------ #

    def find_products(self, query=None, color=None, size=None, category=None):
        if size is not None:
            size = _SIZE_SYNONYMS.get(str(size).strip().lower(), str(size).strip().upper())
        if color is not None:
            color = str(color).strip().lower()
        if category is not None:
            category = str(category).strip().lower()

        def norm_tokens(text):
            tokens = re.findall(r"[a-z0-9]+", text.lower())
            # naive singularization so "tees"/"totes"/"socks" match their names
            return {t[:-1] if len(t) > 3 and t.endswith("s") else t for t in tokens}

        query_tokens = norm_tokens(query) if query else set()
        query_squashed = re.sub(r"[^a-z0-9]", "", query.lower()) if query else ""

        results = []
        products = self.conn.execute(
            "SELECT product_id, product_name, category FROM products ORDER BY product_id"
        ).fetchall()
        for product in products:
            if category and product["category"] != category:
                continue
            all_variants = self.conn.execute(
                "SELECT s.sku, s.color, s.size, s.retail_price_cents,"
                "       i.on_hand_qty, i.reorder_point"
                " FROM skus s LEFT JOIN inventory i ON i.sku = s.sku"
                " WHERE s.product_id = ? ORDER BY s.sku",
                (product["product_id"],),
            ).fetchall()
            name_tokens = norm_tokens(product["product_name"]) | {product["product_id"].lower()}
            if query_tokens:
                matched = len(query_tokens & name_tokens)
                # also allow a direct SKU mention anywhere in the query
                # ("ring up TEE-BLU-M" -> squashed query contains "teeblum")
                sku_hit = any(
                    re.sub(r"[^a-z0-9]", "", v["sku"].lower()) in query_squashed
                    for v in all_variants
                )
                if matched == 0 and not sku_hit:
                    continue
                score = matched / float(len(query_tokens)) + (1.0 if sku_hit else 0.0)
            else:
                score = 0.0

            variants = []
            for sku in all_variants:
                if color and (sku["color"] or "").lower() != color:
                    continue
                if size and (sku["size"] or "").upper() != size:
                    continue
                variants.append({
                    "sku": sku["sku"],
                    "color": sku["color"],
                    "size": sku["size"],
                    "retail_price": cents_to_dollars(sku["retail_price_cents"]),
                    "on_hand_qty": sku["on_hand_qty"],
                    "reorder_point": sku["reorder_point"],
                })
            if (color or size) and not variants:
                continue
            results.append({
                "product_id": product["product_id"],
                "product_name": product["product_name"],
                "category": product["category"],
                "_score": score,
                "variants": variants,
            })

        results.sort(key=lambda r: (-r["_score"], r["product_id"]))
        for r in results:
            del r["_score"]
        return {"products": results, "count": len(results)}

    def find_customers(self, query):
        if not query or not str(query).strip():
            raise StoreError("query is required (a name or email fragment)")
        needle = "%" + str(query).strip().lower() + "%"
        rows = self.conn.execute(
            "SELECT customer_id, name, email, joined_date FROM customers"
            " WHERE lower(name) LIKE ? OR lower(email) LIKE ? ORDER BY customer_id",
            (needle, needle),
        ).fetchall()
        customers = []
        for row in rows:
            orders = self.conn.execute(
                "SELECT o.order_id, o.order_date,"
                "       (SELECT SUM(paid_total_cents) FROM v_line_paid vp"
                "         WHERE vp.order_id = o.order_id) AS total_cents"
                " FROM orders o WHERE o.customer_id = ? ORDER BY o.order_date, o.order_id",
                (row["customer_id"],),
            ).fetchall()
            customers.append({
                "customer_id": row["customer_id"],
                "name": row["name"],
                "email": row["email"],
                "joined_date": row["joined_date"],
                "orders": [
                    {
                        "order_id": o["order_id"],
                        "order_date": o["order_date"],
                        "total_paid": cents_to_dollars(o["total_cents"] or 0),
                    }
                    for o in orders
                ],
            })
        return {"customers": customers, "count": len(customers)}

    # ------------------------------------------------------------------ #
    # pricing (rules 2 & 5)                                              #
    # ------------------------------------------------------------------ #

    def register_price(self, sku, on_date):
        """The per-unit register price for `sku` on `on_date`, before any
        order-level discount. Applies the best (lowest-price) active promotion;
        promotions never stack (rule 5)."""
        row = self._sku_row(sku)
        retail = row["retail_price_cents"]
        best_price, applied = retail, None
        promos = self.conn.execute(
            "SELECT * FROM promotions WHERE start_date <= ? AND end_date >= ?",
            (on_date, on_date),
        ).fetchall()
        for promo in promos:
            applies = (
                (promo["scope_type"] == "product" and promo["scope_ref"] == row["product_id"])
                or (promo["scope_type"] == "category" and promo["scope_ref"] == row["category"])
            )
            if not applies:
                continue
            price = _apply_pct_off(retail, promo["value"])
            if price < best_price:
                best_price, applied = price, promo
        return {
            "retail_price_cents": retail,
            "unit_price_cents": best_price,
            "promo_id": applied["promo_id"] if applied else None,
            "promo_description": applied["description"] if applied else None,
        }

    def price_quote(self, items, date=None, order_discount_pct=0):
        """Price a basket without recording a sale. No stock is changed."""
        on_date = _check_date(date or self.today)
        self._check_discount(order_discount_pct)
        if not items:
            raise StoreError("items must be a non-empty list of {sku, quantity}")
        lines, total = [], 0
        for item in items:
            sku = item.get("sku")
            qty = _check_positive_int(item.get("quantity"), "quantity")
            row = self._sku_row(sku)
            pricing = self.register_price(sku, on_date)
            paid_unit = _apply_pct_off(pricing["unit_price_cents"], order_discount_pct)
            line_total = paid_unit * qty
            total += line_total
            lines.append({
                "sku": row["sku"],
                "description": self._sku_label(row),
                "quantity": qty,
                "retail_price": cents_to_dollars(pricing["retail_price_cents"]),
                "unit_price": cents_to_dollars(pricing["unit_price_cents"]),
                "promo_applied": pricing["promo_id"],
                "promo_description": pricing["promo_description"],
                "paid_unit_price": cents_to_dollars(paid_unit),
                "line_total": cents_to_dollars(line_total),
                "on_hand_qty": row["on_hand_qty"],
                "sufficient_stock": row["on_hand_qty"] is not None and row["on_hand_qty"] >= qty,
            })
        return {
            "date": on_date,
            "order_discount_pct": order_discount_pct,
            "lines": lines,
            "total": cents_to_dollars(total),
        }

    @staticmethod
    def _check_discount(pct):
        if not isinstance(pct, (int, float)) or isinstance(pct, bool) or pct < 0 or pct > 100:
            raise StoreError("order_discount_pct must be a number between 0 and 100")

    # ------------------------------------------------------------------ #
    # sales                                                              #
    # ------------------------------------------------------------------ #

    def ring_up_sale(self, items, date=None, customer_id=None,
                     payment_method="cash", order_discount_pct=0):
        on_date = _check_date(date or self.today)
        if payment_method not in ("cash", "card"):
            raise StoreError("payment_method must be 'cash' or 'card'")
        self._check_discount(order_discount_pct)
        if not items:
            raise StoreError("items must be a non-empty list of {sku, quantity}")
        if customer_id is not None:
            exists = self.conn.execute(
                "SELECT 1 FROM customers WHERE customer_id = ?", (customer_id,)
            ).fetchone()
            if not exists:
                raise StoreError(
                    "unknown customer_id %r. Use find_customers, or omit for a walk-in." % customer_id
                )

        # Validate stock across the whole basket before touching anything.
        needed = {}
        for item in items:
            sku = item.get("sku")
            qty = _check_positive_int(item.get("quantity"), "quantity")
            self._sku_row(sku)
            needed[sku] = needed.get(sku, 0) + qty
        shortages = []
        for sku, qty in needed.items():
            row = self._sku_row(sku)
            on_hand = row["on_hand_qty"] or 0
            if on_hand < qty:
                shortages.append(
                    "%s (%s): requested %d, only %d on hand"
                    % (sku, self._sku_label(row), qty, on_hand)
                )
        if shortages:
            raise StoreError(
                "insufficient stock -- sale NOT recorded. " + "; ".join(shortages)
                + ". You may sell up to the on-hand quantity, or restock first."
            )

        order_id = self._next_id("orders", "order_id", "O-", 4)
        self.conn.execute(
            "INSERT INTO orders (order_id, order_date, customer_id, order_discount_pct, payment_method)"
            " VALUES (?, ?, ?, ?, ?)",
            (order_id, on_date, customer_id, float(order_discount_pct), payment_method),
        )

        lines, total = [], 0
        for line_no, item in enumerate(items, start=1):
            sku, qty = item["sku"], item["quantity"]
            row = self._sku_row(sku)
            pricing = self.register_price(sku, on_date)
            unit_price = pricing["unit_price_cents"]
            paid_unit = _apply_pct_off(unit_price, order_discount_pct)
            self.conn.execute(
                "INSERT INTO order_lines (order_id, line_no, sku, quantity, unit_price_cents, paid_unit_cents)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (order_id, line_no, sku, qty, unit_price, paid_unit),
            )
            self.conn.execute(
                "UPDATE inventory SET on_hand_qty = on_hand_qty - ? WHERE sku = ?",
                (qty, sku),
            )
            line_total = paid_unit * qty
            total += line_total
            on_hand_after = self.conn.execute(
                "SELECT on_hand_qty FROM inventory WHERE sku = ?", (sku,)
            ).fetchone()[0]
            lines.append({
                "line_no": line_no,
                "sku": sku,
                "description": self._sku_label(row),
                "quantity": qty,
                "unit_price": cents_to_dollars(unit_price),
                "promo_applied": pricing["promo_id"],
                "paid_unit_price": cents_to_dollars(paid_unit),
                "line_total": cents_to_dollars(line_total),
                "on_hand_after": on_hand_after,
            })
        self.conn.commit()
        customer = None
        if customer_id:
            c = self.conn.execute(
                "SELECT name FROM customers WHERE customer_id = ?", (customer_id,)
            ).fetchone()
            customer = {"customer_id": customer_id, "name": c["name"]}
        return {
            "order_id": order_id,
            "order_date": on_date,
            "customer": customer or "walk-in",
            "payment_method": payment_method,
            "order_discount_pct": order_discount_pct,
            "lines": lines,
            "total": cents_to_dollars(total),
        }

    def get_order(self, order_id):
        order = self.conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if order is None:
            raise StoreError("unknown order_id %r" % order_id)
        lines = self.conn.execute(
            "SELECT * FROM v_line_paid WHERE order_id = ? ORDER BY line_no", (order_id,)
        ).fetchall()
        returns = self.conn.execute(
            "SELECT * FROM returns WHERE order_id = ? ORDER BY return_id", (order_id,)
        ).fetchall()
        returned_by_sku = {}
        for r in returns:
            returned_by_sku[r["sku"]] = returned_by_sku.get(r["sku"], 0) + r["quantity"]
        sold_by_sku = {}
        for l in lines:
            sold_by_sku[l["sku"]] = sold_by_sku.get(l["sku"], 0) + l["quantity"]
        total = sum(l["paid_total_cents"] for l in lines)
        refunded = sum(r["refund_amount_cents"] for r in returns)
        customer = None
        if order["customer_id"]:
            c = self.conn.execute(
                "SELECT name FROM customers WHERE customer_id = ?", (order["customer_id"],)
            ).fetchone()
            customer = {"customer_id": order["customer_id"], "name": c["name"]}
        return {
            "order_id": order["order_id"],
            "order_date": order["order_date"],
            "customer": customer or "walk-in",
            "payment_method": order["payment_method"],
            "order_discount_pct": order["order_discount_pct"],
            "lines": [
                {
                    "line_no": l["line_no"],
                    "sku": l["sku"],
                    "description": l["product_name"],
                    "quantity": l["quantity"],
                    "unit_price": cents_to_dollars(l["unit_price_cents"]),
                    "paid_unit_price": cents_to_dollars(l["paid_unit_cents"]),
                    "paid_total": cents_to_dollars(l["paid_total_cents"]),
                    "already_returned_qty": returned_by_sku.get(l["sku"], 0),
                    "returnable_qty": sold_by_sku[l["sku"]] - returned_by_sku.get(l["sku"], 0),
                }
                for l in lines
            ],
            "returns": [
                {
                    "return_id": r["return_id"],
                    "return_date": r["return_date"],
                    "sku": r["sku"],
                    "quantity": r["quantity"],
                    "condition": r["condition"],
                    "refund_amount": cents_to_dollars(r["refund_amount_cents"]),
                }
                for r in returns
            ],
            "total_paid": cents_to_dollars(total),
            "total_refunded": cents_to_dollars(refunded),
        }

    def list_orders(self, start_date=None, end_date=None, customer_id=None, limit=50):
        clauses, params = [], []
        if start_date:
            clauses.append("o.order_date >= ?")
            params.append(_check_date(start_date, "start_date"))
        if end_date:
            clauses.append("o.order_date <= ?")
            params.append(_check_date(end_date, "end_date"))
        if customer_id:
            clauses.append("o.customer_id = ?")
            params.append(customer_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            "SELECT o.order_id, o.order_date, o.customer_id, o.order_discount_pct,"
            "       o.payment_method,"
            "       (SELECT SUM(paid_total_cents) FROM v_line_paid vp"
            "         WHERE vp.order_id = o.order_id) AS total_cents"
            " FROM orders o %s ORDER BY o.order_date, o.order_id LIMIT ?" % where,
            params + [limit],
        ).fetchall()
        return {
            "orders": [
                {
                    "order_id": r["order_id"],
                    "order_date": r["order_date"],
                    "customer_id": r["customer_id"] or "walk-in",
                    "order_discount_pct": r["order_discount_pct"],
                    "payment_method": r["payment_method"],
                    "total_paid": cents_to_dollars(r["total_cents"] or 0),
                }
                for r in rows
            ],
            "count": len(rows),
        }

    # ------------------------------------------------------------------ #
    # returns (rule 3)                                                   #
    # ------------------------------------------------------------------ #

    def record_return(self, order_id, sku, quantity, condition, date=None):
        on_date = _check_date(date or self.today)
        _check_positive_int(quantity, "quantity")
        if condition not in ("good", "damaged"):
            raise StoreError("condition must be 'good' or 'damaged'")
        order = self.conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if order is None:
            raise StoreError("unknown order_id %r" % order_id)
        if on_date < order["order_date"]:
            raise StoreError(
                "return date %s is before the order date %s" % (on_date, order["order_date"])
            )
        lines = self.conn.execute(
            "SELECT * FROM v_line_paid WHERE order_id = ? AND sku = ? ORDER BY line_no",
            (order_id, sku),
        ).fetchall()
        if not lines:
            self._sku_row(sku)  # gives a clearer error for a typo'd sku
            raise StoreError(
                "order %s has no line with SKU %s. Use get_order to see its lines."
                % (order_id, sku)
            )
        sold = sum(l["quantity"] for l in lines)
        already = self.conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM returns WHERE order_id = ? AND sku = ?",
            (order_id, sku),
        ).fetchone()[0]
        if quantity > sold - already:
            raise StoreError(
                "cannot return %d x %s on order %s: %d sold, %d already returned,"
                " only %d still returnable"
                % (quantity, sku, order_id, sold, already, sold - already)
            )

        # Refund the price actually paid (rule 3). Consume units line-by-line
        # (FIFO) in case the same SKU appears on multiple lines at different
        # register prices.
        refund, remaining, skip = 0, quantity, already
        for line in lines:
            line_qty = line["quantity"]
            consumed_by_prior = min(skip, line_qty)
            skip -= consumed_by_prior
            available = line_qty - consumed_by_prior
            take = min(available, remaining)
            refund += take * line["paid_unit_cents"]
            remaining -= take
            if remaining == 0:
                break

        return_id = self._next_id("returns", "return_id", "R-", 4)
        self.conn.execute(
            "INSERT INTO returns (return_id, return_date, order_id, sku, quantity, condition, refund_amount_cents)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (return_id, on_date, order_id, sku, quantity, condition, refund),
        )
        restocked = condition == "good"
        if restocked:
            self.conn.execute(
                "UPDATE inventory SET on_hand_qty = on_hand_qty + ? WHERE sku = ?",
                (quantity, sku),
            )
        self.conn.commit()
        row = self._sku_row(sku)
        return {
            "return_id": return_id,
            "return_date": on_date,
            "order_id": order_id,
            "sku": sku,
            "description": self._sku_label(row),
            "quantity": quantity,
            "condition": condition,
            "refund_amount": cents_to_dollars(refund),
            "restocked": restocked,
            "on_hand_qty_now": row["on_hand_qty"],
            "still_returnable_qty": sold - already - quantity,
        }

    # ------------------------------------------------------------------ #
    # promotions (rule 5)                                                #
    # ------------------------------------------------------------------ #

    def create_promotion(self, description, percent_off, scope_type, scope_ref,
                         start_date, end_date):
        if not isinstance(percent_off, (int, float)) or isinstance(percent_off, bool) \
                or percent_off <= 0 or percent_off > 100:
            raise StoreError("percent_off must be a number in (0, 100]")
        _check_date(start_date, "start_date")
        _check_date(end_date, "end_date")
        if start_date > end_date:
            raise StoreError("start_date %s is after end_date %s" % (start_date, end_date))
        if scope_type == "product":
            hit = self.conn.execute(
                "SELECT 1 FROM products WHERE product_id = ?", (scope_ref,)
            ).fetchone()
            if not hit:
                raise StoreError(
                    "unknown product_id %r. Use find_products to get the product_id"
                    " (e.g. P-HOOD), not a SKU." % scope_ref
                )
        elif scope_type == "category":
            cats = [r[0] for r in self.conn.execute("SELECT DISTINCT category FROM products")]
            if scope_ref not in cats:
                raise StoreError("unknown category %r; valid: %s" % (scope_ref, ", ".join(sorted(cats))))
        else:
            raise StoreError("scope_type must be 'product' or 'category'")

        promo_id = self._next_id("promotions", "promo_id", "PR-", 3)
        self.conn.execute(
            "INSERT INTO promotions (promo_id, description, type, value, scope_type, scope_ref, start_date, end_date)"
            " VALUES (?, ?, 'percent_off', ?, ?, ?, ?, ?)",
            (promo_id, description, float(percent_off), scope_type, scope_ref,
             start_date, end_date),
        )
        self.conn.commit()

        if scope_type == "product":
            affected = self.conn.execute(
                "SELECT product_id, product_name FROM products WHERE product_id = ?",
                (scope_ref,),
            ).fetchall()
        else:
            affected = self.conn.execute(
                "SELECT product_id, product_name FROM products WHERE category = ?",
                (scope_ref,),
            ).fetchall()
        preview = []
        for product in affected:
            price = self.conn.execute(
                "SELECT MIN(retail_price_cents) AS p FROM skus WHERE product_id = ?",
                (product["product_id"],),
            ).fetchone()["p"]
            preview.append({
                "product_id": product["product_id"],
                "product_name": product["product_name"],
                "retail_price": cents_to_dollars(price),
                "promo_price": cents_to_dollars(_apply_pct_off(price, percent_off)),
            })
        return {
            "promo_id": promo_id,
            "description": description,
            "type": "percent_off",
            "value": percent_off,
            "scope_type": scope_type,
            "scope_ref": scope_ref,
            "start_date": start_date,
            "end_date": end_date,
            "affected_products": preview,
            "note": "Promotions apply to sales dated within the window (inclusive)"
                    " and never change past sales. If several promotions apply,"
                    " the lowest price wins; they do not stack.",
        }

    def list_promotions(self, active_on=None):
        if active_on:
            _check_date(active_on, "active_on")
            rows = self.conn.execute(
                "SELECT * FROM promotions WHERE start_date <= ? AND end_date >= ?"
                " ORDER BY promo_id",
                (active_on, active_on),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM promotions ORDER BY promo_id").fetchall()
        return {
            "promotions": [dict(r) for r in rows],
            "count": len(rows),
            "as_of": active_on,
        }

    # ------------------------------------------------------------------ #
    # restocking (rule 4)                                                #
    # ------------------------------------------------------------------ #

    def best_supplier(self, product_id):
        """Rule 4: cheapest supplier that can deliver within MAX_LEAD_TIME_DAYS."""
        rows = self.conn.execute(
            "SELECT sc.supplier_id, su.supplier_name, sc.unit_cost_cents, sc.lead_time_days"
            " FROM supplier_catalog sc JOIN suppliers su ON su.supplier_id = sc.supplier_id"
            " WHERE sc.product_id = ?"
            " ORDER BY sc.unit_cost_cents, sc.lead_time_days, sc.supplier_id",
            (product_id,),
        ).fetchall()
        if not rows:
            raise StoreError("no supplier carries product %r" % product_id)
        options = [
            {
                "supplier_id": r["supplier_id"],
                "supplier_name": r["supplier_name"],
                "unit_cost": cents_to_dollars(r["unit_cost_cents"]),
                "lead_time_days": r["lead_time_days"],
                "eligible": r["lead_time_days"] <= MAX_LEAD_TIME_DAYS,
                "excluded_reason": None if r["lead_time_days"] <= MAX_LEAD_TIME_DAYS
                                   else "lead time %dd exceeds the %dd maximum"
                                        % (r["lead_time_days"], MAX_LEAD_TIME_DAYS),
            }
            for r in rows
        ]
        # rows are ordered by (cost, lead time, id), so the first eligible
        # option is the rule-4 winner.
        chosen = next((o for o in options if o["eligible"]), None)
        return {
            "product_id": product_id,
            "chosen": chosen,
            "all_options": options,
        }

    def restock_recommendations(self):
        """SKUs at/below their reorder point, with the rule-4 supplier for each."""
        rows = self.conn.execute(
            "SELECT i.sku, i.on_hand_qty, i.reorder_point, i.reorder_qty,"
            "       s.product_id, s.color, s.size, p.product_name"
            " FROM inventory i JOIN skus s ON s.sku = i.sku"
            " JOIN products p ON p.product_id = s.product_id"
            " WHERE i.on_hand_qty <= i.reorder_point ORDER BY i.sku"
        ).fetchall()
        items, by_supplier = [], {}
        for row in rows:
            supplier = self.best_supplier(row["product_id"])
            chosen = supplier["chosen"]
            item = {
                "sku": row["sku"],
                "product_id": row["product_id"],
                "description": self._sku_label(row),
                "on_hand_qty": row["on_hand_qty"],
                "reorder_point": row["reorder_point"],
                "recommended_order_qty": row["reorder_qty"],
                "best_supplier": chosen,
                "supplier_alternatives": supplier["all_options"],
            }
            items.append(item)
            if chosen:
                by_supplier.setdefault(chosen["supplier_id"], []).append(
                    {"sku": row["sku"], "quantity": row["reorder_qty"]}
                )
        return {
            "items_below_reorder_point": items,
            "count": len(items),
            "purchase_order_plan": [
                {"supplier_id": supplier_id, "items": skus}
                for supplier_id, skus in sorted(by_supplier.items())
            ],
            "note": "Create one purchase order per supplier using purchase_order_plan.",
        }

    def list_suppliers(self):
        suppliers = []
        for su in self.conn.execute("SELECT * FROM suppliers ORDER BY supplier_id"):
            catalog = self.conn.execute(
                "SELECT sc.product_id, p.product_name, sc.unit_cost_cents, sc.lead_time_days"
                " FROM supplier_catalog sc JOIN products p ON p.product_id = sc.product_id"
                " WHERE sc.supplier_id = ? ORDER BY sc.product_id",
                (su["supplier_id"],),
            ).fetchall()
            suppliers.append({
                "supplier_id": su["supplier_id"],
                "supplier_name": su["supplier_name"],
                "catalog": [
                    {
                        "product_id": c["product_id"],
                        "product_name": c["product_name"],
                        "unit_cost": cents_to_dollars(c["unit_cost_cents"]),
                        "lead_time_days": c["lead_time_days"],
                    }
                    for c in catalog
                ],
            })
        return {"suppliers": suppliers}

    def _resolve_supplier(self, supplier):
        """Accept a supplier_id or a (case-insensitive) supplier name."""
        row = self.conn.execute(
            "SELECT * FROM suppliers WHERE supplier_id = ? OR lower(supplier_name) = lower(?)",
            (supplier, supplier),
        ).fetchone()
        if row is None:
            # allow partial name ("Northwind")
            rows = self.conn.execute(
                "SELECT * FROM suppliers WHERE lower(supplier_name) LIKE ?",
                ("%" + str(supplier).lower() + "%",),
            ).fetchall()
            if len(rows) == 1:
                row = rows[0]
        if row is None:
            raise StoreError(
                "unknown supplier %r. Use list_suppliers to see supplier ids and names."
                % supplier
            )
        return row

    def create_purchase_order(self, supplier, items, date=None):
        on_date = _check_date(date or self.today)
        su = self._resolve_supplier(supplier)
        if not items:
            raise StoreError("items must be a non-empty list of {sku, quantity}")
        po_id = self._next_id("purchase_orders", "po_id", "PO-", 4)
        self.conn.execute(
            "INSERT INTO purchase_orders (po_id, supplier_id, created_date, status)"
            " VALUES (?, ?, ?, 'open')",
            (po_id, su["supplier_id"], on_date),
        )
        lines, total = [], 0
        for line_no, item in enumerate(items, start=1):
            sku = item.get("sku")
            qty = _check_positive_int(item.get("quantity"), "quantity")
            row = self._sku_row(sku)
            cost = self.conn.execute(
                "SELECT unit_cost_cents FROM supplier_catalog"
                " WHERE supplier_id = ? AND product_id = ?",
                (su["supplier_id"], row["product_id"]),
            ).fetchone()
            if cost is None:
                raise StoreError(
                    "%s does not supply %s (%s). Use list_suppliers or"
                    " get_restock_recommendations to pick a valid supplier."
                    % (su["supplier_name"], row["product_id"], row["product_name"])
                )
            self.conn.execute(
                "INSERT INTO purchase_order_lines (po_id, line_no, sku, qty_ordered, qty_received, unit_cost_cents)"
                " VALUES (?, ?, ?, ?, 0, ?)",
                (po_id, line_no, sku, qty, cost["unit_cost_cents"]),
            )
            total += qty * cost["unit_cost_cents"]
            lines.append({
                "line_no": line_no,
                "sku": sku,
                "description": self._sku_label(row),
                "qty_ordered": qty,
                "unit_cost": cents_to_dollars(cost["unit_cost_cents"]),
                "line_total": cents_to_dollars(qty * cost["unit_cost_cents"]),
            })
        self.conn.commit()
        return {
            "po_id": po_id,
            "supplier": {"supplier_id": su["supplier_id"], "supplier_name": su["supplier_name"]},
            "created_date": on_date,
            "status": "open",
            "lines": lines,
            "total_cost": cents_to_dollars(total),
        }

    def receive_purchase_order(self, po_id, receipts=None, date=None):
        """Receive stock against a PO. `receipts` is [{sku, quantity}]; omit it
        to receive everything still outstanding."""
        on_date = _check_date(date or self.today)
        po = self.conn.execute(
            "SELECT * FROM purchase_orders WHERE po_id = ?", (po_id,)
        ).fetchone()
        if po is None:
            raise StoreError(
                "unknown po_id %r. Use list_purchase_orders; if the PO was never"
                " recorded in the system, create it with create_purchase_order first,"
                " then receive against it." % po_id
            )
        if po["status"] in ("received", "cancelled"):
            raise StoreError("purchase order %s is already %s" % (po_id, po["status"]))

        lines = self.conn.execute(
            "SELECT * FROM purchase_order_lines WHERE po_id = ? ORDER BY line_no",
            (po_id,),
        ).fetchall()
        outstanding = {}
        for line in lines:
            outstanding[line["sku"]] = outstanding.get(line["sku"], 0) + (
                line["qty_ordered"] - line["qty_received"]
            )
        if receipts is None:
            receipts = [
                {"sku": sku, "quantity": qty} for sku, qty in outstanding.items() if qty > 0
            ]
        if not receipts:
            raise StoreError("nothing outstanding to receive on %s" % po_id)

        received_now = []
        for receipt in receipts:
            sku = receipt.get("sku")
            qty = _check_positive_int(receipt.get("quantity"), "quantity")
            if sku not in outstanding:
                raise StoreError("PO %s has no line for SKU %r" % (po_id, sku))
            if qty > outstanding[sku]:
                raise StoreError(
                    "cannot receive %d x %s on %s: only %d still outstanding"
                    % (qty, sku, po_id, outstanding[sku])
                )
            remaining = qty
            for line in lines:
                if line["sku"] != sku:
                    continue
                capacity = line["qty_ordered"] - line["qty_received"]
                take = min(capacity, remaining)
                if take:
                    self.conn.execute(
                        "UPDATE purchase_order_lines SET qty_received = qty_received + ?"
                        " WHERE po_id = ? AND line_no = ?",
                        (take, po_id, line["line_no"]),
                    )
                    remaining -= take
                if remaining == 0:
                    break
            self.conn.execute(
                "UPDATE inventory SET on_hand_qty = on_hand_qty + ? WHERE sku = ?",
                (qty, sku),
            )
            self.conn.execute(
                "INSERT INTO po_receipts (po_id, sku, quantity, received_date)"
                " VALUES (?, ?, ?, ?)",
                (po_id, sku, qty, on_date),
            )
            outstanding[sku] -= qty
            row = self._sku_row(sku)
            received_now.append({
                "sku": sku,
                "description": self._sku_label(row),
                "quantity_received": qty,
                "on_hand_qty_now": row["on_hand_qty"],
            })

        fully_received = all(v == 0 for v in outstanding.values())
        new_status = "received" if fully_received else "partial"
        self.conn.execute(
            "UPDATE purchase_orders SET status = ? WHERE po_id = ?", (new_status, po_id)
        )
        self.conn.commit()
        return {
            "po_id": po_id,
            "received_date": on_date,
            "received": received_now,
            "still_outstanding": [
                {"sku": sku, "quantity": qty} for sku, qty in outstanding.items() if qty > 0
            ],
            "status": new_status,
        }

    def list_purchase_orders(self, status=None):
        if status is not None and status not in ("open", "partial", "received", "cancelled"):
            raise StoreError("status must be one of open, partial, received, cancelled")
        if status:
            pos = self.conn.execute(
                "SELECT * FROM purchase_orders WHERE status = ? ORDER BY po_id", (status,)
            ).fetchall()
        else:
            pos = self.conn.execute("SELECT * FROM purchase_orders ORDER BY po_id").fetchall()
        out = []
        for po in pos:
            lines = self.conn.execute(
                "SELECT pol.*, s.product_id FROM purchase_order_lines pol"
                " JOIN skus s ON s.sku = pol.sku WHERE pol.po_id = ? ORDER BY pol.line_no",
                (po["po_id"],),
            ).fetchall()
            supplier = self.conn.execute(
                "SELECT supplier_name FROM suppliers WHERE supplier_id = ?",
                (po["supplier_id"],),
            ).fetchone()
            out.append({
                "po_id": po["po_id"],
                "supplier_id": po["supplier_id"],
                "supplier_name": supplier["supplier_name"],
                "created_date": po["created_date"],
                "status": po["status"],
                "lines": [
                    {
                        "sku": l["sku"],
                        "qty_ordered": l["qty_ordered"],
                        "qty_received": l["qty_received"],
                        "qty_outstanding": l["qty_ordered"] - l["qty_received"],
                        "unit_cost": cents_to_dollars(l["unit_cost_cents"]),
                    }
                    for l in lines
                ],
            })
        return {"purchase_orders": out, "count": len(out)}

    # ------------------------------------------------------------------ #
    # reporting (rules 6 & 7)                                            #
    # ------------------------------------------------------------------ #

    def sales_report(self, start_date, end_date):
        """Per-product revenue, refunds, revenue kept, and margin (rule 6) for
        orders dated within [start_date, end_date] and refunds issued within it."""
        _check_date(start_date, "start_date")
        _check_date(end_date, "end_date")
        if start_date > end_date:
            raise StoreError("start_date is after end_date")

        products = {
            r["product_id"]: {
                "product_id": r["product_id"],
                "product_name": r["product_name"],
                "units_sold": 0,
                "gross_cents": 0,
                "refund_cents": 0,
                "good_return_units": 0,
                "return_units": 0,
            }
            for r in self.conn.execute("SELECT product_id, product_name FROM products")
        }
        for line in self.conn.execute(
            "SELECT product_id, quantity, paid_total_cents FROM v_line_paid"
            " WHERE order_date >= ? AND order_date <= ?",
            (start_date, end_date),
        ):
            entry = products[line["product_id"]]
            entry["units_sold"] += line["quantity"]
            entry["gross_cents"] += line["paid_total_cents"]
        for ret in self.conn.execute(
            "SELECT s.product_id, r.quantity, r.condition, r.refund_amount_cents"
            " FROM returns r JOIN skus s ON s.sku = r.sku"
            " WHERE r.return_date >= ? AND r.return_date <= ?",
            (start_date, end_date),
        ):
            entry = products[ret["product_id"]]
            entry["refund_cents"] += ret["refund_amount_cents"]
            entry["return_units"] += ret["quantity"]
            if ret["condition"] == "good":
                entry["good_return_units"] += ret["quantity"]

        report, totals = [], {"gross": 0, "refunds": 0, "kept": 0, "margin": 0, "units": 0}
        for entry in products.values():
            if entry["units_sold"] == 0 and entry["return_units"] == 0:
                continue
            cost_unit = self._product_cost(entry["product_id"])
            cost_of_units_sold = cost_unit * entry["units_sold"]
            cost_reversed_from_restocked_returns = cost_unit * entry["good_return_units"]
            cost = cost_of_units_sold - cost_reversed_from_restocked_returns
            revenue_for_margin = entry["gross_cents"] - entry["refund_cents"]
            margin = revenue_for_margin - cost
            kept = entry["gross_cents"] - entry["refund_cents"]
            totals["gross"] += entry["gross_cents"]
            totals["refunds"] += entry["refund_cents"]
            totals["kept"] += kept
            totals["margin"] += margin
            totals["units"] += entry["units_sold"]
            report.append({
                "product_id": entry["product_id"],
                "product_name": entry["product_name"],
                "units_sold": entry["units_sold"],
                "revenue": cents_to_dollars(entry["gross_cents"]),
                "refunds_issued": cents_to_dollars(entry["refund_cents"]),
                "revenue_kept": cents_to_dollars(kept),
                "units_returned_to_stock": entry["good_return_units"],
                "cost_of_units_sold": cents_to_dollars(cost_of_units_sold),
                "cost_reversed_from_restocked_returns": cents_to_dollars(
                    cost_reversed_from_restocked_returns
                ),
                "cost_of_units_stayed_sold": cents_to_dollars(cost),
                "margin": cents_to_dollars(margin),
                "margin_pct": round(100.0 * margin / revenue_for_margin, 1)
                              if revenue_for_margin > 0 else None,
                "_margin_cents": margin,
            })
        report.sort(key=lambda r: (-r["_margin_cents"], r["product_id"]))
        for rank, row in enumerate(report, start=1):
            row["rank_by_margin"] = rank
            del row["_margin_cents"]
        return {
            "period": {"start_date": start_date, "end_date": end_date},
            "products_by_margin": report,
            "totals": {
                "units_sold": totals["units"],
                "revenue": cents_to_dollars(totals["gross"]),
                "refunds_issued": cents_to_dollars(totals["refunds"]),
                "revenue_kept": cents_to_dollars(totals["kept"]),
                "margin": cents_to_dollars(totals["margin"]),
            },
            "definitions": {
                "revenue": "dollars actually paid on orders dated in the period"
                           " (after order-level discounts)",
                "revenue_kept": "revenue minus refunds issued in the period",
                "margin": "revenue minus refunds, minus Northwind cost of units"
                          " sold in the period, plus a cost reversal for units"
                          " returned to stock in the period. A period with"
                          " restocked returns from earlier sales can therefore"
                          " show a negative cost adjustment.",
            },
        }

    def stockout_report(self):
        """Rule 7: velocity = units sold in May 2026; days of cover uses current
        on-hand summed across a product's variants; flag if any variant is at/below
        its reorder point or the product has < 14 days of cover."""
        window_start, window_end = VELOCITY_WINDOW
        products = []
        for product in self.conn.execute(
            "SELECT product_id, product_name FROM products ORDER BY product_id"
        ):
            variants = self.conn.execute(
                "SELECT s.sku, s.color, s.size, i.on_hand_qty, i.reorder_point"
                " FROM skus s JOIN inventory i ON i.sku = s.sku"
                " WHERE s.product_id = ? ORDER BY s.sku",
                (product["product_id"],),
            ).fetchall()
            on_hand = sum(v["on_hand_qty"] for v in variants)
            monthly_units = self.conn.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM v_line_paid"
                " WHERE product_id = ? AND order_date >= ? AND order_date <= ?",
                (product["product_id"], window_start, window_end),
            ).fetchone()[0]
            daily = monthly_units / 30.0
            days_of_cover = round(on_hand / daily, 1) if daily > 0 else None
            below = [
                {
                    "sku": v["sku"],
                    "color": v["color"],
                    "size": v["size"],
                    "on_hand_qty": v["on_hand_qty"],
                    "reorder_point": v["reorder_point"],
                }
                for v in variants
                if v["on_hand_qty"] <= v["reorder_point"]
            ]
            low_cover = days_of_cover is not None and days_of_cover < DAYS_OF_COVER_THRESHOLD
            at_risk = bool(below) or low_cover
            reasons = []
            if below:
                reasons.append(
                    "at/below reorder point: " + ", ".join(
                        "%s (%d <= %d)" % (b["sku"], b["on_hand_qty"], b["reorder_point"])
                        for b in below
                    )
                )
            if low_cover:
                reasons.append(
                    "only %.1f days of cover (< %d)" % (days_of_cover, DAYS_OF_COVER_THRESHOLD)
                )
            products.append({
                "product_id": product["product_id"],
                "product_name": product["product_name"],
                "total_on_hand": on_hand,
                "units_sold_in_window": monthly_units,
                "daily_velocity": round(daily, 2),
                "days_of_cover": days_of_cover,
                "variants_at_or_below_reorder_point": below,
                "about_to_stock_out": at_risk,
                "reasons": reasons,
            })
        return {
            "velocity_window": {"start_date": window_start, "end_date": window_end},
            "about_to_stock_out": [p for p in products if p["about_to_stock_out"]],
            "all_products": products,
        }

    # ------------------------------------------------------------------ #
    # read-only SQL escape hatch                                         #
    # ------------------------------------------------------------------ #

    _READ_ACTIONS = frozenset({
        sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
    })

    def run_query(self, sql, limit=200):
        """Execute a single read-only SELECT. Anything that would write is denied
        by a SQLite authorizer, not by string inspection."""
        if not sql or not sql.strip():
            raise StoreError("sql is required")

        def authorizer(action, *_args):
            if action in Store._READ_ACTIONS:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        self.conn.set_authorizer(authorizer)
        try:
            cursor = self.conn.execute(sql)
            columns = [d[0] for d in cursor.description] if cursor.description else []
            rows = cursor.fetchmany(limit + 1)
        except sqlite3.Warning as exc:
            raise StoreError("only a single statement is allowed: %s" % exc)
        except sqlite3.DatabaseError as exc:
            raise StoreError("query failed: %s" % exc)
        finally:
            # set_authorizer(None) only clears the hook on Python >= 3.11;
            # install an allow-everything authorizer for older interpreters.
            self.conn.set_authorizer(lambda *_a: sqlite3.SQLITE_OK)
        truncated = len(rows) > limit
        rows = rows[:limit]
        return {
            "columns": columns,
            "rows": [list(row) for row in rows],
            "row_count": len(rows),
            "truncated": truncated,
            "note": "All *_cents columns are integer cents; divide by 100 for dollars.",
        }
