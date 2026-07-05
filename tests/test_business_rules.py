"""Offline verification of every frozen business rule against the seed data,
including the exact expected outcomes of the 10 published test prompts.
Runs with the standard library only:  python3 -m unittest discover tests -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from store_agent import db
from store_agent.services import Store, StoreError


def fresh_store():
    return Store(db.build(db.connect()))


class TestSeedLoad(unittest.TestCase):
    def setUp(self):
        self.store = fresh_store()

    def test_row_counts(self):
        conn = self.store.conn
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 5)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM skus").fetchone()[0], 13)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 4)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 15)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM order_lines").fetchone()[0], 22)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM returns").fetchone()[0], 1)

    def test_money_is_cents(self):
        price = self.store.conn.execute(
            "SELECT retail_price_cents FROM skus WHERE sku = 'TOTE'"
        ).fetchone()[0]
        self.assertEqual(price, 1800)

    def test_paid_price_view_matches_dictionary_example(self):
        # O-1006 (10% order discount): Navy-L hoodie paid 54.00, tote paid 16.20
        rows = {
            r["sku"]: r["paid_unit_cents"]
            for r in self.store.conn.execute(
                "SELECT sku, paid_unit_cents FROM v_line_paid WHERE order_id = 'O-1006'"
            )
        }
        self.assertEqual(rows["HOOD-NVY-L"], 5400)
        self.assertEqual(rows["TOTE"], 1620)


class TestPromotionsAndPricing(unittest.TestCase):
    """Rules 2 and 5."""

    def setUp(self):
        self.store = fresh_store()

    def test_no_promo_today(self):
        quote = self.store.price_quote([{"sku": "TEE-BLU-M", "quantity": 1}])
        self.assertEqual(quote["lines"][0]["unit_price"], "25.00")
        self.assertIsNone(quote["lines"][0]["promo_applied"])

    def test_seeded_promo_window_inclusive(self):
        # Spring Tee Sale: 20% off P-TEE, 2026-05-01..2026-05-07 inclusive
        for date, expected in [("2026-04-30", "25.00"), ("2026-05-01", "20.00"),
                               ("2026-05-07", "20.00"), ("2026-05-08", "25.00")]:
            quote = self.store.price_quote([{"sku": "TEE-BLK-S", "quantity": 1}], date=date)
            self.assertEqual(quote["lines"][0]["unit_price"], expected, "on " + date)

    def test_prompt8_hoodie_promo_flow(self):
        """Prompt 8: 20% off all hoodies 06-20..06-22; Gray M hoodie on 06-21 = 48.00."""
        promo = self.store.create_promotion(
            "Hoodie sale", 20, "product", "P-HOOD", "2026-06-20", "2026-06-22")
        self.assertEqual(promo["affected_products"][0]["promo_price"], "48.00")
        sale = self.store.ring_up_sale(
            [{"sku": "HOOD-GRY-M", "quantity": 1}], date="2026-06-21")
        self.assertEqual(sale["lines"][0]["unit_price"], "48.00")
        self.assertEqual(sale["total"], "48.00")
        # outside the window the price snaps back
        quote = self.store.price_quote([{"sku": "HOOD-GRY-M", "quantity": 1}], date="2026-06-23")
        self.assertEqual(quote["lines"][0]["unit_price"], "60.00")

    def test_lower_price_wins_no_stacking(self):
        self.store.create_promotion("A", 10, "product", "P-HOOD", "2026-06-20", "2026-06-22")
        self.store.create_promotion("B", 25, "category", "apparel", "2026-06-20", "2026-06-22")
        quote = self.store.price_quote([{"sku": "HOOD-GRY-M", "quantity": 1}], date="2026-06-21")
        # 25% wins (45.00); promos never stack (would be 40.50)
        self.assertEqual(quote["lines"][0]["unit_price"], "45.00")

    def test_promotions_never_change_past_sales(self):
        before = self.store.get_order("O-1004")["total_paid"]
        self.store.create_promotion("retro", 50, "product", "P-HOOD", "2026-05-01", "2026-05-31")
        self.assertEqual(self.store.get_order("O-1004")["total_paid"], before)

    def test_order_discount_proration_rounds_half_up(self):
        # 18.00 with 10% off -> 16.20 exactly; 12.00 with 12.5% -> 10.50
        quote = self.store.price_quote(
            [{"sku": "TOTE", "quantity": 1}], order_discount_pct=10)
        self.assertEqual(quote["lines"][0]["paid_unit_price"], "16.20")
        quote = self.store.price_quote(
            [{"sku": "MUG", "quantity": 1}], order_discount_pct=12.5)
        self.assertEqual(quote["lines"][0]["paid_unit_price"], "10.50")

    def test_fractional_discount_paid_price_is_stored_exactly(self):
        # 25.00 with 99.9% off -> 2.5 cents, rounded half-up to 0.03.
        # Receipts, get_order, and refunds must agree exactly.
        sale = self.store.ring_up_sale(
            [{"sku": "TEE-BLU-M", "quantity": 1}], order_discount_pct=99.9)
        self.assertEqual(sale["lines"][0]["paid_unit_price"], "0.03")
        order = self.store.get_order(sale["order_id"])
        self.assertEqual(order["lines"][0]["paid_unit_price"], "0.03")
        ret = self.store.record_return(sale["order_id"], "TEE-BLU-M", 1, "good")
        self.assertEqual(ret["refund_amount"], "0.03")

    def test_promo_scope_validation(self):
        with self.assertRaises(StoreError):
            self.store.create_promotion("x", 20, "product", "HOOD-GRY-M",  # sku, not product
                                        "2026-06-20", "2026-06-22")
        with self.assertRaises(StoreError):
            self.store.create_promotion("x", 20, "category", "shoes",
                                        "2026-06-20", "2026-06-22")
        with self.assertRaises(StoreError):
            self.store.create_promotion("x", 120, "product", "P-TEE",
                                        "2026-06-20", "2026-06-22")
        with self.assertRaises(StoreError):
            self.store.create_promotion("x", 20, "product", "P-TEE",
                                        "2026-06-22", "2026-06-20")


class TestSales(unittest.TestCase):
    def setUp(self):
        self.store = fresh_store()

    def test_prompt1_two_tees_and_tote(self):
        """Prompt 1: 2x TEE-BLU-M + 1 TOTE, walk-in, cash, today = $68.00."""
        sale = self.store.ring_up_sale(
            [{"sku": "TEE-BLU-M", "quantity": 2}, {"sku": "TOTE", "quantity": 1}],
            payment_method="cash")
        self.assertEqual(sale["total"], "68.00")
        self.assertEqual(sale["customer"], "walk-in")
        self.assertEqual(sale["order_id"], "O-1016")  # ids continue the seed sequence
        on_hand = self.store.conn.execute(
            "SELECT on_hand_qty FROM inventory WHERE sku='TEE-BLU-M'").fetchone()[0]
        self.assertEqual(on_hand, 20)  # 22 - 2

    def test_prompt2_overselling_blocked(self):
        """Prompt 2: 10 totes requested, only 4 on hand -> rejected, nothing recorded."""
        with self.assertRaises(StoreError) as ctx:
            self.store.ring_up_sale([{"sku": "TOTE", "quantity": 10}])
        self.assertIn("only 4 on hand", str(ctx.exception))
        self.assertEqual(
            self.store.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 15)
        on_hand = self.store.conn.execute(
            "SELECT on_hand_qty FROM inventory WHERE sku='TOTE'").fetchone()[0]
        self.assertEqual(on_hand, 4)

    def test_prompt3_medium_hoodie_is_ambiguous(self):
        """Prompt 3: 'a hoodie in medium' matches two SKUs -> the agent must ask."""
        found = self.store.find_products(query="hoodie", size="medium")
        self.assertEqual(found["count"], 1)
        variants = found["products"][0]["variants"]
        self.assertEqual({v["sku"] for v in variants}, {"HOOD-GRY-M", "HOOD-NVY-M"})

    def test_basket_with_repeated_sku_checks_total(self):
        with self.assertRaises(StoreError):
            self.store.ring_up_sale(
                [{"sku": "TOTE", "quantity": 3}, {"sku": "TOTE", "quantity": 2}])
        ok = self.store.ring_up_sale(
            [{"sku": "TOTE", "quantity": 2}, {"sku": "TOTE", "quantity": 2}])
        self.assertEqual(ok["total"], "72.00")

    def test_unknown_sku_and_customer(self):
        with self.assertRaises(StoreError):
            self.store.ring_up_sale([{"sku": "NOPE", "quantity": 1}])
        with self.assertRaises(StoreError):
            self.store.ring_up_sale([{"sku": "TOTE", "quantity": 1}], customer_id="C-999")

    def test_sale_with_order_discount(self):
        sale = self.store.ring_up_sale(
            [{"sku": "HOOD-NVY-L", "quantity": 2}, {"sku": "TOTE", "quantity": 1}],
            customer_id="C-001", payment_method="card", order_discount_pct=10)
        # mirrors O-1006: 2 x 54.00 + 16.20
        self.assertEqual(sale["total"], "124.20")


class TestReturns(unittest.TestCase):
    """Rule 3."""

    def setUp(self):
        self.store = fresh_store()

    def test_prompt6_good_hoodie_return_refunds_paid_price(self):
        """Prompt 6: 1 Navy L hoodie from O-1006 (10% discount) -> $54.00, restocked."""
        before = self.store.conn.execute(
            "SELECT on_hand_qty FROM inventory WHERE sku='HOOD-NVY-L'").fetchone()[0]
        result = self.store.record_return("O-1006", "HOOD-NVY-L", 1, "good")
        self.assertEqual(result["refund_amount"], "54.00")
        self.assertTrue(result["restocked"])
        self.assertEqual(result["on_hand_qty_now"], before + 1)
        # both units of the line are now back: a third return must fail
        self.assertEqual(result["still_returnable_qty"], 0)
        with self.assertRaises(StoreError):
            self.store.record_return("O-1006", "HOOD-NVY-L", 1, "good")

    def test_prompt7_damaged_tote_no_restock(self):
        """Prompt 7: tote from O-1006 damaged -> refund $16.20, stock unchanged."""
        before = self.store.conn.execute(
            "SELECT on_hand_qty FROM inventory WHERE sku='TOTE'").fetchone()[0]
        result = self.store.record_return("O-1006", "TOTE", 1, "damaged")
        self.assertEqual(result["refund_amount"], "16.20")
        self.assertFalse(result["restocked"])
        after = self.store.conn.execute(
            "SELECT on_hand_qty FROM inventory WHERE sku='TOTE'").fetchone()[0]
        self.assertEqual(after, before)

    def test_refund_uses_historical_price_not_current(self):
        # Put tees on 50% off today; the May sale still refunds at what was paid.
        self.store.create_promotion("half off", 50, "product", "P-TEE",
                                    "2026-06-01", "2026-06-30")
        result = self.store.record_return("O-1005", "TEE-BLU-S", 1, "good")
        self.assertEqual(result["refund_amount"], "25.00")  # paid full price on 05-08

    def test_over_return_rejected(self):
        with self.assertRaises(StoreError) as ctx:
            self.store.record_return("O-1001", "TEE-BLU-M", 3, "good")
        self.assertIn("2 sold", str(ctx.exception))

    def test_return_wrong_sku_rejected(self):
        with self.assertRaises(StoreError):
            self.store.record_return("O-1001", "TOTE", 1, "good")

    def test_return_date_before_order_rejected(self):
        with self.assertRaises(StoreError):
            self.store.record_return("O-1001", "TEE-BLU-M", 1, "good", date="2026-04-01")


class TestRestocking(unittest.TestCase):
    """Rule 4 and the purchase-order flow."""

    def setUp(self):
        self.store = fresh_store()

    def test_tote_supplier_is_northwind_despite_cheaper_pioneer(self):
        result = self.store.best_supplier("P-TOTE")
        self.assertEqual(result["chosen"]["supplier_id"], "SUP-NW")
        self.assertEqual(result["chosen"]["unit_cost"], "7.00")
        pioneer = [o for o in result["all_options"] if o["supplier_id"] == "SUP-PG"][0]
        self.assertFalse(pioneer["eligible"])
        self.assertIn("14d", pioneer["excluded_reason"])

    def test_mug_supplier_is_pioneer_at_exactly_10_days(self):
        result = self.store.best_supplier("P-MUG")
        self.assertEqual(result["chosen"]["supplier_id"], "SUP-PG")  # 4.50, 10d <= 10d
        self.assertEqual(result["chosen"]["unit_cost"], "4.50")

    def test_prompt4_only_tote_needs_reordering(self):
        recs = self.store.restock_recommendations()
        self.assertEqual(recs["count"], 1)
        item = recs["items_below_reorder_point"][0]
        self.assertEqual(item["sku"], "TOTE")
        self.assertEqual(item["recommended_order_qty"], 50)
        self.assertEqual(item["best_supplier"]["supplier_id"], "SUP-NW")
        plan = recs["purchase_order_plan"]
        self.assertEqual(plan, [{"supplier_id": "SUP-NW",
                                 "items": [{"sku": "TOTE", "quantity": 50}]}])

    def test_reorder_point_boundary_is_at_or_below(self):
        # SOCK: on_hand 40, reorder point 15 -> not flagged; drop to exactly 15 -> flagged
        self.store.conn.execute("UPDATE inventory SET on_hand_qty = 15 WHERE sku='SOCK'")
        recs = self.store.restock_recommendations()
        self.assertIn("SOCK", [i["sku"] for i in recs["items_below_reorder_point"]])

    def test_prompt5_po_partial_receipt(self):
        """Prompt 5: PO for 50 totes from Northwind; 40 arrive -> stock 44, status partial."""
        po = self.store.create_purchase_order(
            "Northwind", [{"sku": "TOTE", "quantity": 50}])
        self.assertEqual(po["supplier"]["supplier_id"], "SUP-NW")
        self.assertEqual(po["total_cost"], "350.00")  # 50 x 7.00
        result = self.store.receive_purchase_order(
            po["po_id"], [{"sku": "TOTE", "quantity": 40}])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["still_outstanding"], [{"sku": "TOTE", "quantity": 10}])
        on_hand = self.store.conn.execute(
            "SELECT on_hand_qty FROM inventory WHERE sku='TOTE'").fetchone()[0]
        self.assertEqual(on_hand, 44)
        # receiving the remainder completes the PO
        done = self.store.receive_purchase_order(po["po_id"])
        self.assertEqual(done["status"], "received")
        with self.assertRaises(StoreError):
            self.store.receive_purchase_order(po["po_id"])

    def test_over_receiving_rejected(self):
        po = self.store.create_purchase_order("SUP-NW", [{"sku": "TOTE", "quantity": 50}])
        with self.assertRaises(StoreError):
            self.store.receive_purchase_order(po["po_id"], [{"sku": "TOTE", "quantity": 60}])

    def test_po_from_supplier_that_does_not_carry_product(self):
        with self.assertRaises(StoreError):
            self.store.create_purchase_order("SUP-PG", [{"sku": "TEE-BLU-M", "quantity": 30}])
        # the failed PO must leave nothing behind (dispatcher would roll back;
        # emulate it here)
        self.store.conn.rollback()
        count = self.store.conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0]
        self.assertEqual(count, 0)


class TestReporting(unittest.TestCase):
    """Rules 6 and 7 against hand-computed seed numbers."""

    def setUp(self):
        self.store = fresh_store()

    def test_prompt9_may_margins(self):
        report = self.store.sales_report("2026-05-01", "2026-05-31")
        by_id = {r["product_id"]: r for r in report["products_by_margin"]}
        self.assertEqual(by_id["P-TEE"]["margin"], "420.00")
        self.assertEqual(by_id["P-HOOD"]["margin"], "282.00")
        self.assertEqual(by_id["P-SOCK"]["margin"], "120.00")
        self.assertEqual(by_id["P-TOTE"]["margin"], "108.20")
        self.assertEqual(by_id["P-MUG"]["margin"], "70.00")
        ranking = [r["product_id"] for r in report["products_by_margin"]]
        self.assertEqual(ranking, ["P-TEE", "P-HOOD", "P-SOCK", "P-TOTE", "P-MUG"])

    def test_may_revenue_and_revenue_kept(self):
        report = self.store.sales_report("2026-05-01", "2026-05-31")
        self.assertEqual(report["totals"]["revenue"], "1786.20")
        self.assertEqual(report["totals"]["refunds_issued"], "54.00")
        self.assertEqual(report["totals"]["revenue_kept"], "1732.20")
        by_id = {r["product_id"]: r for r in report["products_by_margin"]}
        self.assertEqual(by_id["P-HOOD"]["revenue"], "588.00")
        self.assertEqual(by_id["P-HOOD"]["revenue_kept"], "534.00")
        self.assertEqual(by_id["P-HOOD"]["units_sold"], 10)
        self.assertEqual(by_id["P-HOOD"]["units_returned_to_stock"], 1)
        self.assertEqual(by_id["P-HOOD"]["cost_of_units_stayed_sold"], "252.00")

    def test_report_period_with_prior_sale_return_shows_cost_reversal(self):
        self.store.record_return("O-1006", "HOOD-NVY-L", 1, "good", date="2026-06-19")
        report = self.store.sales_report("2026-06-19", "2026-06-19")
        hoodie = report["products_by_margin"][0]
        self.assertEqual(hoodie["revenue"], "0.00")
        self.assertEqual(hoodie["refunds_issued"], "54.00")
        self.assertEqual(hoodie["cost_of_units_sold"], "0.00")
        self.assertEqual(hoodie["cost_reversed_from_restocked_returns"], "28.00")
        self.assertEqual(hoodie["cost_of_units_stayed_sold"], "-28.00")
        self.assertEqual(hoodie["margin"], "-26.00")

    def test_prompt10_stockout_is_only_the_tote(self):
        report = self.store.stockout_report()
        flagged = {p["product_id"]: p for p in report["about_to_stock_out"]}
        self.assertEqual(list(flagged), ["P-TOTE"])
        tote = flagged["P-TOTE"]
        self.assertEqual(tote["days_of_cover"], 12.0)  # 4 / (10/30)
        self.assertTrue(tote["variants_at_or_below_reorder_point"])
        by_id = {p["product_id"]: p for p in report["all_products"]}
        self.assertEqual(by_id["P-TEE"]["days_of_cover"], 105.0)
        self.assertEqual(by_id["P-HOOD"]["days_of_cover"], 90.0)
        self.assertEqual(by_id["P-SOCK"]["days_of_cover"], 60.0)
        self.assertFalse(by_id["P-MUG"]["about_to_stock_out"])

    def test_stockout_uses_current_stock(self):
        # Restocking the tote above both thresholds clears the flag.
        po = self.store.create_purchase_order("SUP-NW", [{"sku": "TOTE", "quantity": 50}])
        self.store.receive_purchase_order(po["po_id"])
        report = self.store.stockout_report()
        self.assertEqual(report["about_to_stock_out"], [])

    def test_zero_velocity_product_not_flagged_by_cover(self):
        # A product with no May sales has undefined days of cover; it is flagged
        # only via its reorder point.
        self.store.conn.execute("DELETE FROM order_lines WHERE sku = 'MUG'")
        report = self.store.stockout_report()
        mug = [p for p in report["all_products"] if p["product_id"] == "P-MUG"][0]
        self.assertIsNone(mug["days_of_cover"])
        self.assertFalse(mug["about_to_stock_out"])


class TestSearchAndQuery(unittest.TestCase):
    def setUp(self):
        self.store = fresh_store()

    def test_plural_and_exact_sku_lookup(self):
        self.assertEqual(
            self.store.find_products(query="Canvas Totes")["products"][0]["product_id"],
            "P-TOTE")
        self.assertEqual(
            self.store.find_products(query="ring up TEE-BLU-M")["products"][0]["product_id"],
            "P-TEE")
        self.assertEqual(self.store.find_products(query="hoodie")["count"], 1)
        self.assertEqual(self.store.find_products()["count"], 5)

    def test_customer_search(self):
        result = self.store.find_customers("sarah")
        self.assertEqual(result["customers"][0]["customer_id"], "C-001")
        self.assertEqual(len(result["customers"][0]["orders"]), 3)

    def test_query_tool_is_read_only(self):
        out = self.store.run_query("SELECT COUNT(*) AS n FROM orders")
        self.assertEqual(out["rows"][0][0], 15)
        for evil in [
            "DELETE FROM orders",
            "UPDATE inventory SET on_hand_qty = 0",
            "DROP TABLE orders",
            "INSERT INTO suppliers VALUES ('X', 'X')",
            "PRAGMA foreign_keys = OFF",
        ]:
            with self.assertRaises(StoreError):
                self.store.run_query(evil)
        # still intact
        self.assertEqual(
            self.store.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 15)


class TestToolExecutor(unittest.TestCase):
    def test_error_rolls_back_partial_state(self):
        import json
        from store_agent.tools import make_executor
        conn = db.build(db.connect())
        executor = make_executor(conn)
        # Pioneer doesn't carry tees: the PO header must not survive the failure.
        output, is_error = executor.execute(
            "create_purchase_order",
            {"supplier": "SUP-PG", "items": [{"sku": "TEE-BLU-M", "quantity": 10}]})
        self.assertTrue(is_error)
        self.assertIn("does not supply", json.loads(output)["error"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0], 0)

    def test_every_tool_has_a_handler_and_valid_schema(self):
        from store_agent.tools import TOOLS, make_executor
        executor = make_executor(db.build(db.connect()))
        for tool in TOOLS:
            self.assertIn(tool["name"], executor._handlers)
            self.assertEqual(tool["input_schema"]["type"], "object")
            self.assertTrue(tool["description"])


if __name__ == "__main__":
    unittest.main()
