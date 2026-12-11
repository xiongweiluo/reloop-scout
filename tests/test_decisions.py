import unittest
from pathlib import Path

from recovery.catalog import Catalog
from recovery.decisions import evaluate_recovery, route_by_id


ROOT = Path(__file__).resolve().parents[1]


class KallaxSeedTest(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog.load(ROOT)
        self.case = {
            "buyback_credit": 0,
            "declared_defects": [{"type": "stain", "location": "top panel", "source": "staff_report"}],
            "reported_missing": [{"part_id": "101339", "qty": 2}],
        }
        self.product = {
            "article_id": "202.758.14",
            "currency": "CHF",
            "retail_price": 29.95,
            "category": "shelf_unit",
            "materials_kg": {"particleboard": 15.5, "plastic": 0.3},
        }
        self.parts = [
            {
                "part_id": "101339",
                "name": "Wooden dowel",
                "expected_qty": 14,
                "blocks_sale_without_repair": True,
            },
            {
                "part_id": "104321",
                "name": "Frame screw",
                "expected_qty": 8,
                "blocks_sale_without_repair": True,
            },
            {
                "part_id": "100372",
                "name": "Bracket screw",
                "expected_qty": 4,
                "blocks_sale_without_repair": True,
            },
            {
                "part_id": "115753",
                "name": "Wall bracket",
                "expected_qty": 2,
                "blocks_sale_without_repair": True,
            },
            {
                "part_id": "103693",
                "name": "Wall fitting",
                "expected_qty": 2,
                "blocks_sale_without_repair": True,
            },
            {
                "part_id": "115754",
                "name": "Bracket cover",
                "expected_qty": 2,
                "blocks_sale_without_repair": False,
            },
            {
                "part_id": "10002300",
                "name": "Floor protector",
                "expected_qty": 4,
                "blocks_sale_without_repair": False,
            },
            {
                "part_id": "100001",
                "name": "Allen key",
                "expected_qty": 1,
                "role": "tool",
                "blocks_sale_without_repair": False,
            },
        ]

    def test_case_articles_fitting_sources_and_stock_keys_resolve(self):
        catalog = self.catalog
        for case in catalog.internal_cases():
            self.assertIn(case["article_id"], catalog.products_by_id)
        for part in catalog.parts:
            product = catalog.product(part["article_id"])
            if part.get("dummy"):
                self.assertIsNone(part["manual_page"])
                self.assertIn(part["manual_id"], ("", product["manual_id"]))
            else:
                self.assertEqual(part["manual_id"], product["manual_id"])
            self.assertIn(part["part_id"], catalog.stock_by_id)
            if part.get("image"):
                self.assertTrue((ROOT / part["image"]).is_file())
        alex = catalog.parts_for("004.735.46")
        self.assertEqual({r["part_id"]: r["expected_qty"] for r in alex},
                         {"110519": 20, "110907": 4, "105021": 10, "118331": 34, "101345": 16,
                          "119251": 18, "103114": 16, "10061614": 4, "100001": 1})

    def test_missing_prices_keep_routes_eligible_with_qualified_ranking(self):
        self.product.pop("retail_price")
        result = self._evaluate(missing={}, defects=[])
        direct = route_by_id(result, "sell_without_repair")
        self.assertTrue(direct["eligible"])
        self.assertIsNone(direct["revenue"])
        self.assertIsNone(direct["net"])
        self.assertEqual(result["recommended_route_id"], "recover_parts")
        self.assertIn("Best among priced actions", result["recommendation_note"])
        self.assertIn("no price estimate", result["recommendation_note"])
        self.product["retail_price"] = 29.95
        priced = self._evaluate(missing={}, defects=[])
        self.assertEqual(priced["recommended_route_id"], "sell_without_repair")
        self.assertEqual(route_by_id(priced, "sell_without_repair")["net"], 17.97)

    def test_excessive_negative_and_unlisted_counts_require_recount(self):
        for counts in ({"101339": 15}, {"101339": -1}, {"unknown": 1}):
            with self.subTest(counts=counts):
                result = self._evaluate(missing=counts)
                self.assertFalse(any(r["eligible"] for r in result["routes"]))
                self.assertIn(next(iter(counts)), result["routes"][0]["reason"])

    def test_plan_table(self):
        self.case["buyback_credit"] = None
        result = self._evaluate()
        self.assertEqual((result["grade"], result["repaired_grade"]), ("very_good", "as_new"))
        repair = route_by_id(result, "clean_and_repair")
        direct = route_by_id(result, "sell_without_repair")
        harvest = route_by_id(result, "recover_parts")
        recycling = route_by_id(result, "recycle")
        self.assertTrue(repair["eligible"])
        self.assertEqual(repair["revenue"], 17.97)
        self.assertEqual(repair["cost"], 6.0)
        self.assertEqual(repair["net"], 11.97)
        self.assertEqual(repair["minutes"], 15)
        self.assertFalse(direct["eligible"])
        self.assertIsNone(direct["revenue"])
        self.assertEqual((harvest["revenue"], harvest["cost"], harvest["net"]), (6.65, 2.0, 4.65))
        self.assertEqual((recycling["revenue"], recycling["cost"], recycling["net"]), (0.96, 0.5, 0.46))
        self.assertEqual(result["recommended_route_id"], "clean_and_repair")
        self.assertEqual((result["buyback_credit"], result["buyback_source"]), (10.48, "reference"))
        self.assertEqual(repair["after_buyback"], 1.49)
        reserved = {row["part_id"]: row["qty"] for row in repair["parts_to_reserve"]}
        self.assertEqual(reserved, {"101339": 2})

    def test_functional_fault_goes_to_diagnosis_before_parts_recovery(self):
        faults = [{"type": "jammed_drawer", "location": "Top drawer"}]
        evaluation = self._evaluate(missing={}, defects=faults)
        self.assertEqual(evaluation["recommended_route_id"], "clean_and_repair")
        repair = route_by_id(evaluation, "clean_and_repair")
        self.assertEqual((repair["minutes"], repair["cost"], repair["net"]), (None, None, None))
        self.catalog.assumptions["repair_capacity_free"] = 0
        self.assertEqual(self._evaluate(missing={}, defects=faults)["recommended_route_id"], "hold_for_inspection")

    def test_staff_free_text_can_request_diagnosis_without_a_missing_part(self):
        for message in ("Drawer won’t open", "Drawer is jammed", "The runner sticks"):
            result = self._evaluate(missing={}, defects=[dict(type="other", note=message, source="staff_report")])
            self.assertEqual(result["recommended_route_id"], "clean_and_repair")
            self.assertFalse(route_by_id(result, "sell_without_repair")["eligible"])
            self.assertIsNone(route_by_id(result, "clean_and_repair")["cost"])
        result = self._evaluate(missing={}, defects=[], functional_notes="Motor intermittently cuts out")
        self.assertEqual(result["recommended_route_id"], "clean_and_repair")
        for message in ("Not stuck", "No longer jammed", "Sticker stuck to the panel"):
            result = self._evaluate(missing={}, defects=[dict(type="other", note=message)])
            self.assertTrue(route_by_id(result, "sell_without_repair")["eligible"])
        result = self._evaluate(missing={}, defects=[dict(type="other", note="Appears stuck", source="vision")])
        self.assertTrue(route_by_id(result, "sell_without_repair")["eligible"])

    def test_buyback_is_reported_after_the_return_and_never_changes_the_ranking(self):
        zero = self._evaluate(buyback_credit=0)
        self.assertEqual((zero["buyback_credit"], zero["buyback_source"]), (0, "recorded"))
        result = self._evaluate(buyback_credit=10)
        repair = route_by_id(result, "clean_and_repair")
        self.assertEqual((repair["net"], repair["after_buyback"]), (11.97, 1.97))
        offered = self._evaluate(grade="well_used", offer=50)
        repair = route_by_id(offered, "clean_and_repair")
        self.assertEqual((offered["buyback_credit"], offered["buyback_source"]), (50.0, "confirmed"))
        self.assertEqual((repair["net"], repair["after_buyback"]), (11.97, -38.03))
        self.assertEqual(offered["recommended_route_id"], "clean_and_repair")

    def test_staff_grade_sets_the_as_is_price(self):
        for grade, price in (("as_new", 17.97), ("very_good", 14.98), ("well_used", 11.98)):
            with self.subTest(grade=grade):
                result = self._evaluate(missing={"101339": 0}, grade=grade)
                self.assertEqual(route_by_id(result, "sell_without_repair")["revenue"], price)
        closed = self._evaluate(missing={"101339": 0}, grade="not_resellable")
        self.assertFalse(route_by_id(closed, "sell_without_repair")["eligible"])

    def test_close_returns_follow_the_reuse_order(self):
        result = self._evaluate(missing={}, defects=[])
        self.assertEqual(result["recommended_route_id"], "sell_without_repair")
        self.assertEqual(route_by_id(result, "sell_without_repair")["net"], 17.97)

    def test_direct_sale_opens_when_fittings_are_complete(self):
        result = self._evaluate(missing={"101339": 0})
        direct = route_by_id(result, "sell_without_repair")
        self.assertTrue(direct["eligible"])
        self.assertEqual(direct["revenue"], 14.98)

    def test_safety_hold_closes_resale(self):
        result = self._evaluate(defects=[{"type": "safety", "location": "frame", "source": "staff_report"}])
        self.assertTrue(result["safety_hold"])
        self.assertEqual(result["recommended_route_id"], "hold_for_inspection")
        self.assertFalse(route_by_id(result, "clean_and_repair")["eligible"])

    def test_stock_shortage_blocks_repair(self):
        stock = dict(self.catalog.stock_by_id)
        stock["101339"] = {"part_id": "101339", "available_qty": 1, "unit_cost": 0.4}
        result = self._evaluate(stock=stock)
        repair = route_by_id(result, "clean_and_repair")
        self.assertFalse(repair["eligible"])
        self.assertIn("101339", repair["reason"])

    def test_crack_in_a_repairable_item_requires_inspection(self):
        for source in ("vision", "staff_report"):
            with self.subTest(source=source):
                defects = self.case["declared_defects"] + [
                    {"type": "crack", "location": "left side panel", "source": source}
                ]
                result = self._evaluate(defects=defects)
                eligible = [route for route in result["routes"] if route["eligible"]]
                self.assertEqual([route["id"] for route in eligible], ["hold_for_inspection"])
                self.assertIn("left side panel", " ".join(eligible[0]["actions"]))
                self.assertEqual(eligible[0]["parts_to_reserve"], [])

    def _evaluate(self, missing=None, defects=None, stock=None, buyback_credit=None, grade=None, offer=None, functional_notes=""):
        if missing is None:
            missing = {row["part_id"]: int(row["qty"]) for row in self.case["reported_missing"]}
        return evaluate_recovery(
            product=self.product,
            parts=self.parts,
            stock=self.catalog.stock_by_id if stock is None else stock,
            assumptions=self.catalog.assumptions,
            defects=self.case["declared_defects"] if defects is None else defects,
            missing_qty=missing,
            damaged_qty={},
            functional_notes=functional_notes,
            sale_price_override=None,
            buyback_credit=self.case["buyback_credit"] if buyback_credit is None else buyback_credit,
            grade=grade,
            buyback_offer=offer,
        )


if __name__ == "__main__":
    unittest.main()
