import json
import shutil
import sqlite3
from contextlib import closing
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from recovery.catalog import Catalog
from recovery.decisions import route_by_id
from recovery.review import ReviewConflict, evaluate_snapshot, last_inspection, ticket_review
from recovery.tickets import TicketStore


ROOT = Path(__file__).resolve().parents[1]


class TicketApprovalTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        shutil.copytree(ROOT / "data", self.root / "data")
        self.store = TicketStore(self.root / "recovery.db", self.root)
        self.stock_path = self.root / "data" / "stock.json"

    def review(self, case_id="REC-001", route_id="clean_and_repair", **changes):
        catalog = Catalog.load(self.root)
        snapshot = {
            "case_id": case_id, "article_id": "202.758.14", "identity_confirmed": True,
            "checklist_confirmed": True, "defects": catalog.cases[0]["declared_defects"],
            "missing_qty": {"101339": 2}, "damaged_qty": {}, "functional_notes": "",
            "sale_price": 22.0, "buyback_credit": 0.0, "condition_summary": "Staff inspection",
        }
        packet = self.store.photo_evidence(case_id)
        if packet is None:
            packet = self.store.start_staff_checks(case_id, snapshot["article_id"], {}, 0)
            for check in packet["checks"]:
                packet = self.store.record_check(case_id, check["id"], "verified", "Fixture inspector",
                                                 "Physical check recorded for " + check["requirement"], packet["revision"])
        snapshot.update(photo_evidence=packet, photos={})
        snapshot.update(changes)
        result = evaluate_snapshot(snapshot, catalog, self.store.reserved_qty())
        return ticket_review(snapshot, catalog, result, route_id)

    def set_stock(self, qty):
        stock = json.loads(self.stock_path.read_text())
        next(part for part in stock if part["part_id"] == "101339")["available_qty"] = qty
        self.stock_path.write_text(json.dumps(stock))

    def test_new_intake_photo_blocks_an_older_draft(self):
        item = self.store.receive(["202.758.14"], confirmed=True, registered_by="desk")[0]
        identity = {key: item[key] for key in ("intake_id", "component_id", "seller_claims")}
        review = self.review(item["case_id"], seller_source=None, missing_qty={}, **identity)
        draft = self.store.write_review(review)
        self.store.update_intake_photos(item["case_id"], {}, {"New photo": self.store.archive_photo(b"detail")})
        with self.assertRaisesRegex(ReviewConflict, "New photo"):
            self.store.write_review(review, ticket_id=draft["ticket_id"], expected_revision=draft["revision"], approve=True)
        self.assertEqual(self.store.get(draft["ticket_id"])["status"], "draft")
        self.assertFalse(self.store.allocations(draft["ticket_id"]))

    def test_legacy_department_upgrade_preserves_named_assignee(self):
        order = self.store.write_review(self.review(), approve=True, actor="intake")
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("PRAGMA user_version=3")
            db.execute("UPDATE tickets SET department='Repair bench', assignee='technician'")
        reopened = TicketStore(self.store.path, self.root).get(order["ticket_id"])
        self.assertEqual(reopened["department"], "Recovery workshop")
        self.assertEqual(reopened["assignee"], "technician")

    def test_department_receipt_has_one_recipient_per_handoff(self):
        order = self.store.write_review(self.review(), approve=True, actor="intake")
        key = order["ticket_id"]
        self.assertEqual(order["department"], "Recovery workshop")
        self.store.receive_order(key, "technician", order["revision"])
        self.store.receive_order(key, "technician", order["revision"])
        with self.assertRaises(ReviewConflict):
            self.store.receive_order(key, "other", order["revision"])
        received = self.store.get(key)
        self.assertEqual(received["received_by"], "technician")
        self.assertEqual(received["revision"], order["revision"] + 1)
        self.assertEqual(self.store.ticket_page(0, query="technician")[1], 1)

    def test_ticket_approval_reserves_parts_once(self):
        review = self.review()
        draft = self.store.write_review(review)
        self.assertEqual((draft["ticket_id"], draft["revision"]), ("RT-001", 1))
        self.assertEqual(self.store.reserved_qty(), {})
        for _ in range(2):
            approved = self.store.write_review(review, ticket_id="RT-001", expected_revision=1, approve=True)
            self.assertEqual(approved["status"], "approved")
        self.assertEqual(len(approved["history"]), 2)
        self.assertEqual(self.store.reserved_qty(), {"101339": 2})

    def test_completion_consumes_once_and_reopen_requires_new_approval(self):
        self.set_stock(4)
        ticket = self.store.write_review(self.review(), approve=True)
        with self.assertRaisesRegex(ReviewConflict, "final repair check"):
            self.store.update_status(ticket["ticket_id"], "closed", actor="bench", expected_revision=1)
        self.assertEqual(self.store.reserved_qty(), {"101339": 2})
        closed = self.store.update_status(ticket["ticket_id"], "closed", expected_revision=1, actor="bench", final_check=True)
        self.assertEqual(closed["history"][-1]["final_check"]["employee"], "bench")
        self.assertEqual(self.store.update_status(ticket["ticket_id"], "closed"), closed)
        self.assertEqual(self.store.reserved_qty(), {})
        self.assertEqual(self.store.unavailable_qty(), {"101339": 2})
        reopened = self.store.update_status(ticket["ticket_id"], "draft", expected_revision=closed["revision"])
        self.assertFalse(self.store.reserved_qty())
        with self.assertRaisesRegex(ReviewConflict, "save a new draft"):
            self.store.write_review(ticket["review"], ticket_id=ticket["ticket_id"],
                                    expected_revision=reopened["revision"], approve=True)
        revised = self.review()
        saved = self.store.write_review(revised, ticket_id=ticket["ticket_id"], expected_revision=reopened["revision"])
        self.assertEqual(saved["revision"], reopened["revision"] + 1)
        again = self.store.write_review(revised, ticket_id=ticket["ticket_id"], expected_revision=saved["revision"], approve=True)
        self.assertEqual(self.store.unavailable_qty(), {"101339": 4})
        self.store.update_status(ticket["ticket_id"], "cancelled", expected_revision=again["revision"])
        self.assertEqual([r["state"] for r in self.store.allocations(ticket["ticket_id"])], ["consumed", "released"])
        self.assertEqual(self.store.unavailable_qty(), {"101339": 2})

    def test_cancel_releases_stock_and_old_order_cannot_reopen_over_active_one(self):
        self.set_stock(2)
        old = self.store.write_review(self.review(), approve=True)
        self.store.update_status(old["ticket_id"], "in_progress")
        with self.assertRaises(ReviewConflict):
            self.store.update_status(old["ticket_id"], "cancelled", expected_revision=1)
        self.store.update_status(old["ticket_id"], "cancelled")
        self.assertFalse(self.store.unavailable_qty())
        new = self.store.write_review(self.review(), approve=True)
        with self.assertRaisesRegex(ReviewConflict, "Another work order"):
            self.store.update_status(old["ticket_id"], "draft")
        self.assertEqual(self.store.open_for_case("REC-001")["ticket_id"], new["ticket_id"])
        self.assertEqual(self.store.reserved_qty(), {"101339": 2})

    def test_legacy_closed_stock_waits_for_named_reconciliation(self):
        ticket = self.store.write_review(self.review(), approve=True)
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE tickets SET status='closed'")
            conn.execute("CREATE TABLE old_stock AS SELECT id,ticket_id,part_id,qty FROM reservations")
            conn.execute("DROP TABLE reservations")
            conn.execute("ALTER TABLE old_stock RENAME TO reservations")
        migrated = TicketStore(self.store.path, self.root)
        allocation = migrated.allocations(ticket["ticket_id"])[0]
        self.assertEqual(allocation["state"], "legacy_unreconciled")
        self.assertFalse(migrated.reserved_qty())
        self.assertEqual(migrated.unavailable_qty(), {"101339": 2})
        migrated.reconcile_legacy_stock(ticket["ticket_id"], allocation["id"], "released", "Employee", "Count sheet 7", 1)
        self.assertFalse(migrated.unavailable_qty())
        with self.assertRaises(ReviewConflict):
            migrated.reconcile_legacy_stock(ticket["ticket_id"], allocation["id"], "consumed", "Employee", "Second count", 2)

    def test_cancelling_a_hold_does_not_clear_it(self):
        ticket = self.held_ticket()
        self.store.update_status(ticket["ticket_id"], "cancelled")
        with self.assertRaisesRegex(ReviewConflict, "passing physical inspection"):
            self.store.write_review(self.review(), approve=True)
        again = self.held_ticket()
        self.inspect(again, "passed")
        self.assertIsNone(self.store.unresolved_hold("REC-001"))

    def test_same_case_cannot_create_a_second_open_ticket(self):
        review = self.review()
        self.store.write_review(review)
        with self.assertRaises(ReviewConflict):
            self.store.write_review(review, approve=True)
        self.assertEqual(len(self.store.list_tickets()), 1)
        self.assertEqual(self.store.reserved_qty(), {})

    def test_changed_evidence_route_or_estimate_requires_a_new_revision(self):
        original = self.review()
        draft = self.store.write_review(original)
        version = {"ticket_id": draft["ticket_id"], "expected_revision": 1}
        for changed in [
            self.review(missing_qty={"101339": 3}), self.review(route_id="recycle"),
            self.review(functional_notes="Movement reported."), self.review(valuation={"grade": "well_used", "offer": 5.0}),
            self.review(photos={"Front": "replacement photo digest"}),
        ]:
            with self.subTest(review=changed), self.assertRaises(ReviewConflict):
                self.store.write_review(changed, **version, approve=True)
        self.assertEqual(self.store.get("RT-001"), draft)
        self.assertEqual(self.store.reserved_qty(), {})
        revised = self.review(missing_qty={"101339": 3})
        saved = self.store.write_review(revised, **version)
        self.assertEqual(saved["revision"], 2)
        with self.assertRaises(ReviewConflict):
            self.store.write_review(original, **version, approve=True)
        with self.assertRaises(ReviewConflict):
            self.store.write_review(original, **version)
        self.store.write_review(revised, ticket_id="RT-001", expected_revision=2, approve=True)
        self.assertEqual(self.store.reserved_qty(), {"101339": 3})

    def test_direct_approval_reloads_stock_and_rolls_back_all_parts(self):
        review = self.review(missing_qty={"101339": 2, "104321": 1})
        self.set_stock(1)
        with self.assertRaisesRegex(ReviewConflict, "101339"):
            self.store.write_review(review, approve=True)
        self.assertEqual(self.store.list_tickets(), [])
        self.assertEqual(self.store.reserved_qty(), {})

    def test_approval_rechecks_route_eligibility_and_prices(self):
        review = self.review()
        draft = self.store.write_review(review)
        path = self.root / "data" / "assumptions.json"
        original = json.loads(path.read_text())
        for change in [{"repair_capacity_free": 0}, {"labour_rate_per_hour": 24}]:
            path.write_text(json.dumps({**original, **change}))
            with self.subTest(change=change), self.assertRaises(ReviewConflict):
                self.store.write_review(review, ticket_id="RT-001", expected_revision=1, approve=True)
            self.assertEqual(self.store.get("RT-001"), draft)
            self.assertEqual(self.store.reserved_qty(), {})

    def test_last_repair_slot_is_atomic_and_returns_after_completion_or_cancellation(self):
        path = self.root / "data" / "assumptions.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "repair_capacity_free": 1}))
        catalog = Catalog.load(self.root)
        drafts = [self.store.write_review(self.review(case_id=key)) for key in ("A", "B")]
        barrier = Barrier(2)
        def approve(draft):
            barrier.wait(timeout=5)
            try:
                self.store.write_review(draft["review"], ticket_id=draft["ticket_id"], expected_revision=1, approve=True)
                return "approved"
            except ReviewConflict as exc:
                self.assertIn("capacity", str(exc))
                return "draft"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(approve, drafts), ["approved", "draft"])
        active, waiting = sorted(self.store.list_tickets(), key=lambda item: item["status"])
        self.store.update_status(active["ticket_id"], "in_progress")
        self.assertEqual(self.store.repair_capacity_free(catalog), 0)
        self.assertFalse(route_by_id(self.store.evaluate(waiting["review"]["inspection"], catalog), "clean_and_repair")["eligible"])
        self.store.update_status(active["ticket_id"], "closed", actor="bench", final_check=True)
        self.assertEqual(self.store.repair_capacity_free(catalog), 1)
        self.store.write_review(waiting["review"], ticket_id=waiting["ticket_id"], expected_revision=1, approve=True)
        self.store.update_status(waiting["ticket_id"], "cancelled")
        self.assertEqual(self.store.repair_capacity_free(catalog), 1)

    def test_simultaneous_approvals_compete_for_the_same_stock(self):
        self.set_stock(2)
        drafts = [self.store.write_review(self.review(case_id=case_id)) for case_id in ("A", "B")]
        barrier = Barrier(2)

        def approve(draft):
            barrier.wait(timeout=5)
            try:
                self.store.write_review(draft["review"], ticket_id=draft["ticket_id"],
                                        expected_revision=1, approve=True)
            except ReviewConflict as exc:
                return str(exc)
            return "approved"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(approve, drafts))
        self.assertEqual(outcomes.count("approved"), 1)
        self.assertTrue(any("101339" in message for message in outcomes))
        self.assertEqual(sorted(row["status"] for row in self.store.list_tickets()), ["approved", "draft"])
        self.assertEqual(self.store.reserved_qty(), {"101339": 2})

    def test_queue_cannot_bypass_review(self):
        self.store.write_review(self.review())
        for status in ("approved", "closed", "inspection", "in_progress"):
            with self.subTest(status=status), self.assertRaises(ReviewConflict):
                self.store.update_status("RT-001", status)
        self.assertEqual(self.store.reserved_qty(), {})

    def test_inspection_ticket_can_be_approved_without_reserving_parts(self):
        review = self.review(route_id="hold_for_inspection", defects=[{"type": "crack", "location": "leg"}])
        ticket = self.store.write_review(review, approve=True)
        self.assertIn("leg", " ".join(ticket["actions"]))
        self.assertEqual(ticket["status"], "approved")
        self.assertEqual(self.store.reserved_qty(), {})

    def held_ticket(self):
        review = self.review(route_id="hold_for_inspection", defects=[
            {"type": "crack", "location": "side panel"}, {"type": "stain", "location": "top"},
        ])
        return self.store.write_review(review, approve=True)

    def inspect(self, ticket, outcome, **overrides):
        fields = dict(expected_revision=ticket["revision"], inspector="Alex",
                      findings="Side panel and joints checked.", outcome=outcome)
        return self.store.record_inspection(ticket["ticket_id"], **{**fields, **overrides})

    def test_failed_inspection_persists_and_prevents_early_release(self):
        held = self.held_ticket()
        failed = self.inspect(held, "failed")
        reopened = TicketStore(self.store.path, self.root).get(held["ticket_id"])
        self.assertEqual(reopened, failed)
        event = last_inspection(reopened)
        self.assertEqual((event["outcome"], event["inspector"], event["note"]),
                         ("failed", "Alex", "Side panel and joints checked."))
        self.assertTrue(event["at"])
        self.assertEqual(failed["status"], "inspection")
        for state in ("in_progress", "closed", "reassessment", "approved"):
            with self.subTest(state=state), self.assertRaises(ReviewConflict):
                self.store.update_status(held["ticket_id"], state)
        with self.assertRaises(ReviewConflict):
            self.store.write_review(self.review(), ticket_id=held["ticket_id"],
                                    expected_revision=failed["revision"], approve=True)
        with self.assertRaises(ReviewConflict):
            self.inspect(held, "passed")
        self.assertEqual(self.store.reserved_qty(), {})

    def test_reinspection_uses_original_evidence_and_current_stock(self):
        held = self.held_ticket()
        failed = self.inspect(held, "failed")
        self.set_stock(1)
        passed = self.inspect(failed, "passed")
        self.assertEqual(passed["status"], "reassessment")
        self.assertEqual([e["outcome"] for e in passed["history"] if "outcome" in e], ["failed", "passed"])
        result = last_inspection(passed)
        snapshot = passed["review"]["inspection"]
        self.assertEqual(result["evidence"], held["review"]["inspection"])
        catalog = Catalog.load(self.root)
        evaluation = evaluate_snapshot(snapshot, catalog, {}, result)
        self.assertFalse(evaluation["safety_hold"])
        self.assertFalse(route_by_id(evaluation, "clean_and_repair")["eligible"])
        self.assertFalse(route_by_id(evaluation, "sell_without_repair")["eligible"])
        self.assertEqual(evaluation["recommended_route_id"], "recover_parts")
        chosen = ticket_review(snapshot, catalog, evaluation, "recover_parts")
        with self.assertRaises(ReviewConflict):
            self.store.write_review(chosen, ticket_id=held["ticket_id"],
                                    expected_revision=passed["revision"], approve=True)
        draft = self.store.write_review(chosen, ticket_id=held["ticket_id"], expected_revision=passed["revision"])
        approved = self.store.write_review(chosen, ticket_id=held["ticket_id"],
                                           expected_revision=draft["revision"], approve=True)
        self.assertEqual(len(self.store.list_tickets()), 1)
        self.assertEqual(approved["route_id"], "recover_parts")
        self.assertEqual(last_inspection(approved), result)
        self.assertEqual(self.store.reserved_qty(), {})
        changed = {**snapshot, "defects": snapshot["defects"] + [{"type": "crack", "location": "frame"}]}
        self.assertTrue(evaluate_snapshot(changed, catalog, {}, result)["safety_hold"])

    def test_results_require_complete_inputs_and_a_held_ticket(self):
        held = self.held_ticket()
        for changes in [{"inspector": "  "}, {"findings": ""}, {"outcome": "unknown"}]:
            with self.subTest(changes=changes), self.assertRaises(ReviewConflict):
                self.store.record_inspection(held["ticket_id"], expected_revision=1, **{
                    **dict(outcome="passed", inspector="Alex", findings="Checked."), **changes})
        regular = self.store.write_review(self.review(case_id="B"), approve=True)
        with self.assertRaises(ReviewConflict):
            self.inspect(regular, "passed")
        self.assertEqual(self.store.get(held["ticket_id"]), held)

    def test_two_inspectors_cannot_record_conflicting_results_for_the_same_revision(self):
        held = self.held_ticket()
        barrier = Barrier(2)

        def submit(outcome):
            barrier.wait(timeout=5)
            try:
                self.inspect(held, outcome)
                return True
            except ReviewConflict:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(submit, ["failed", "passed"])).count(True), 1)
        final = self.store.get(held["ticket_id"])
        self.assertEqual(len([e for e in final["history"] if "outcome" in e]), 1)
        self.assertEqual(final["revision"], 2)

    def test_legacy_hold_requires_reconfirmed_original_evidence(self):
        held = self.held_ticket()
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE tickets SET revision = 0, review_json = NULL")
        legacy = self.store.get(held["ticket_id"])
        with self.assertRaises(ReviewConflict):
            self.inspect(legacy, "passed")
        original = held["review"]["inspection"]
        with self.assertRaises(ReviewConflict):
            self.inspect(legacy, "passed", verified_snapshot={**original, "defects": []})
        passed = self.inspect(legacy, "passed", verified_snapshot=original)
        self.assertEqual(last_inspection(passed)["evidence"], original)

    def test_legacy_draft_requires_explicit_review_after_migration(self):
        review = self.review()
        self.store.write_review(review)
        # Rebuild the original table layout without relying on SQLite DROP COLUMN support.
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(tickets)")
                       if row[1] not in ("revision", "review_json")]
            conn.execute("ALTER TABLE tickets RENAME TO legacy_rows")
            conn.execute("CREATE TABLE tickets AS SELECT " + ", ".join(columns) + " FROM legacy_rows")
            conn.execute("DROP TABLE legacy_rows")
        migrated = TicketStore(self.store.path, self.root)
        self.assertIsNone(migrated.get("RT-001")["review"])
        with self.assertRaises(ReviewConflict):
            migrated.write_review(review, ticket_id="RT-001", expected_revision=0, approve=True)
        fresh = migrated.write_review(review, ticket_id="RT-001", expected_revision=0)
        self.assertEqual(fresh["revision"], 1)
        migrated.write_review(review, ticket_id="RT-001", expected_revision=1, approve=True)
        self.assertEqual(migrated.reserved_qty(), {"101339": 2})
