"""Condition grading, hand-off and refund regressions at the desk and transaction boundaries."""
import os
from pathlib import Path
from shutil import copy, copytree
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.staff_session import staff_app
from recovery.catalog import Catalog
from recovery.handoff import has_seller, item_origin
from recovery.review import ReviewConflict, ticket_review
from recovery.tickets import TicketStore
from recovery.valuation import buyback_offer, suggest_grade

ROOT = Path(__file__).resolve().parents[1]


class ValuationWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, RECOVERY_OFFLINE="1"))
        copy(ROOT / "app.py", self.root)
        copytree(ROOT / "data", self.root / "data")
        self.store = TicketStore(self.root / "var/recovery.db", self.root)
        self.catalog = Catalog.load(self.root)
        self.staff = "test-staff"
        self.article = "802.055.02"

    def test_repeat_views_preserve_price_and_separate_marks_change_grade(self):
        product = self.catalog.product("004.735.46")
        mark = dict(type="scratch", location="left side", note="Small scratch", source="vision")
        def grade(rows):
            return suggest_grade(rows, "", product, self.catalog.assumptions)[0]
        for fields in ({}, {"observation_group": "review-1:mark-1"}):
            rows = [dict(mark, **fields, photo_label=str(n)) for n in range(3)]
            self.assertEqual(grade(rows), grade(rows[:1]))
            self.assertEqual(buyback_offer(product, self.catalog.assumptions, grade(rows))["reference"], 27.98)
        self.assertEqual(grade([dict(mark, observation_group=str(i)) for i in range(3)]), "well_used")
        self.assertEqual(grade([dict(mark, photo_label="one view")] * 3), "well_used")

    def test_recount_requires_new_signoff_without_reissuing_refund(self):
        article = "202.758.14"
        case = self.store.receive([article], confirmed=True, registered_by=self.staff, origin="customer_buyback")[0]
        cid = case["case_id"]
        packet = self.store.start_staff_checks(cid, article, {}, 0)
        for check in packet["checks"]:
            packet = self.store.record_check(cid, check["id"], "verified", self.staff, "Initial check", packet["revision"])
        app = staff_app(str(self.root / "app.py")).run()
        app.button(key="resume_" + cid).click().run()
        app.button(key="nav_2").click().run()
        app.button(key="confirm_valuation").click().run()
        app.button(key="refund_issued").click().run()
        initial = self.store.component(cid)
        app.button(key="nav_3").click().run()
        next(w for w in app.number_input if w.label == "Missing").set_value(2).run()
        next(b for b in app.button if b.label == "Confirm count and continue").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state.step, 2)
        self.assertFalse(any(b.key == "confirm_valuation" for b in app.button))
        packet = self.store.photo_evidence(cid)
        pending = [c for c in packet["checks"] if c["status"] == "pending"]
        self.assertEqual([c["requirement"] for c in pending], ["identity_fittings"])
        self.store.record_check(cid, pending[0]["id"], "verified", self.staff, "Two dowels missing", packet["revision"])
        app.run()
        self.assertTrue(any("2 missing" in w.value for w in app.info))
        self.assertFalse(any("No defects recorded" in w.value for w in app.info))
        app.button(key="confirm_valuation").click().run()
        self.assertFalse(app.exception)
        updated = self.store.component(cid)
        self.assertNotEqual(initial["confirmed_valuation"]["findings"], updated["confirmed_valuation"]["findings"])
        self.assertEqual(initial["refund_receipt"], updated["refund_receipt"])
        self.assertFalse(any(b.key == "refund_issued" for b in app.button))

    def test_failed_check_revokes_offer_and_preserves_issued_receipt(self):
        case = self.store.receive([self.article], confirmed=True, registered_by=self.staff, origin="customer_buyback")[0]
        cid = case["case_id"]
        app = staff_app(str(self.root / "app.py")).run()
        app.button(key="resume_" + cid).click().run()
        self.assertFalse(any(b.key == "confirm_valuation" for b in app.button))
        packet = self.store.start_staff_checks(cid, self.article, {}, 0)
        for check in packet["checks"]:
            packet = self.store.record_check(cid, check["id"], "verified", self.staff, "Fixture passed", packet["revision"])
        app.run()
        app.button(key="confirm_valuation").click().run()
        confirmed = self.store.component(cid)["confirmed_valuation"]
        self.assertEqual(confirmed["offer"], 65.25)
        app.button(key="refund_issued").click().run()
        receipt = self.store.component(cid)["refund_receipt"]
        self.assertEqual(receipt["amount"], 65.25)
        check = next(c for c in packet["checks"] if c["requirement"] == "mounting_face")
        packet = self.store.record_check(cid, check["id"], "failed", self.staff, "Mounting screw is loose", packet["revision"])
        app.run()
        self.assertFalse(app.exception)
        self.assertFalse(any(b.key in ("refund_issued", "confirm_valuation") for b in app.button))
        self.assertFalse(any(w.value.startswith("Confirmed ·") for w in app.success))
        self.assertTrue(any("Previously issued" in w.value for w in app.caption))
        self.store.record_check(cid, check["id"], "verified", self.staff, "Attachment physically rechecked", packet["revision"])
        app.run()
        self.assertFalse(any(w.value.startswith("Confirmed ·") for w in app.success))
        app.button(key="confirm_valuation").click().run()
        self.assertFalse(app.exception)
        self.assertNotEqual(self.store.component(cid)["confirmed_valuation"]["findings"], confirmed["findings"])
        self.assertEqual(self.store.component(cid)["refund_receipt"], receipt)
        self.assertFalse(any(b.key == "refund_issued" for b in app.button))

    def test_origin_and_stale_payment_are_checked_in_the_store(self):
        self.assertIsNone(item_origin(dict(intake_id="old", channel="internal_recovery")))
        self.assertFalse(has_seller(dict(intake_id="old", seller_claims=["A gift"])))
        case = self.store.receive([self.article], registered_by=self.staff, confirmed=True, origin="customer_buyback")[0]
        cid = case["case_id"]
        with self.assertRaises(ReviewConflict):
            self.store.receive([self.article], registered_by=self.staff, confirmed=True, origin="internal_recovery",
                               intake_id=case["intake_id"])
        packet = self.store.start_staff_checks(cid, self.article, {}, 0)
        for check in packet["checks"]:
            packet = self.store.record_check(cid, check["id"], "verified", self.staff, "Passed", packet["revision"])
        snap = dict(case, defects=[], functional_notes="", photos={}, photo_evidence=packet, missing_qty={},
                    damaged_qty={}, checklist_confirmed=True, sale_price=None, condition_summary="Checked")
        review = ticket_review(snap, self.catalog, self.store.evaluate(snap, self.catalog), "sell_without_repair")
        with self.assertRaisesRegex(ReviewConflict, "Confirm the condition grade"):
            self.store.write_review(review, approve=True)
        app = staff_app(str(self.root / "app.py")).run()
        app.button(key="resume_" + cid).click().run()
        app.button(key="nav_2").click().run()
        app.button(key="confirm_valuation").click().run()
        quote = self.store.component(cid)["confirmed_valuation"]
        with self.assertRaisesRegex(ReviewConflict, "Another employee"):
            self.store.confirm_valuation(snap, dict(quote, offer=60.0), previous=None)
        self.store.record_check(cid, check["id"], "failed", self.staff, "Failed on recheck", packet["revision"])
        with self.assertRaises(ReviewConflict):
            self.store.record_refund(snap, quote, self.staff)
        self.assertNotIn("refund_receipt", self.store.component(cid))

    def test_waiting_queue_opens_the_fifth_order_and_team_records_receipt(self):
        store = TicketStore(self.store.path, self.root, staff_teams={"bench": ("Recovery workshop",)})
        tickets = {}
        for i in range(5):
            c = store.receive([self.article], registered_by=self.staff, confirmed=True, intake_id=f"IN-wait-{i}")[0]
            snap = dict(c, defects=[], functional_notes="", photos={}, missing_qty={}, damaged_qty={},
                        checklist_confirmed=True, sale_price=None, condition_summary="Checks pending")
            review = ticket_review(snap, self.catalog, store.evaluate(snap, self.catalog), "hold_for_inspection")
            tickets[c["case_id"]] = store.write_review(review, approve=True, actor=self.staff)
        app = staff_app(str(self.root / "app.py")).run()
        before = {b.key for b in app.button if b.key and b.key.startswith("resume_")}
        self.assertEqual(len(before), 3)
        app.button(key="more_waiting").click().run()
        all_keys = {b.key for b in app.button if b.key and b.key.startswith("resume_")}
        self.assertEqual(all_keys, {"resume_" + cid for cid in tickets})
        key = sorted(all_keys - before)[0]
        app.button(key=key).click().run()
        cid = key.removeprefix("resume_")
        self.assertEqual(app.session_state.loaded_case, cid)
        ticket = tickets[cid]
        with self.assertRaises(ReviewConflict):
            store.receive_order(ticket["ticket_id"], "desk", ticket["revision"])
        store.receive_order(ticket["ticket_id"], "bench", ticket["revision"])
        self.assertEqual(store.get(ticket["ticket_id"])["received_by"], "bench")
