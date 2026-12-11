import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.staff_session import open_item, staff_app

from recovery.tickets import TicketStore


ROOT = Path(__file__).resolve().parents[1]


class FirstIntakeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, RECOVERY_OFFLINE="1", PYTHON_DOTENV_DISABLED="1"))
        shutil.copy(ROOT / "app.py", root)
        shutil.copytree(ROOT / "data", root / "data")
        self.ui = staff_app(str(root / "app.py")).run()
        self.store = TicketStore(root / "var/recovery.db", root)
        # Old unassigned deliveries still open and can finish their inspection.
        self.case = self.store.receive(["602.054.28"], "Seller reports a mark on the edge.")[0]["case_id"]
        open_item(self.ui, self.case)
        self.ui.button(key="nav_1").click().run()

    def field(self, kind, label):
        return next(w for w in getattr(self.ui, kind) if w.label == label)

    def click(self, label):
        btn = self.field("button", label)
        self.assertFalse(btn.disabled, label)
        btn.click().run()
        self.assertFalse(list(self.ui.exception), label)

    def scan(self, number):
        self.field("text_input", "Article number on label").set_value(number).run()
        self.click("Confirm match")

    def test_catalogue_lookup_populates_match_and_requires_confirmation(self):
        record = self.store.receive(["202.758.14"])[0]
        open_item(self.ui, record["case_id"])
        self.ui.button(key="nav_1").click().run()
        self.field("text_input", "Product name or article number").set_value("KALLAX").run()
        self.ui.button(key="pick_202.758.14").click().run()
        self.assertEqual(self.field("text_input", "Article number on label").value, "202.758.14")
        self.assertNotIn("Add photos", [w.label for w in self.ui.button])
        self.click("Confirm match")
        self.assertNotIn("Confirm match", [w.label for w in self.ui.button])
        self.ui.button(key="nav_0").click().run()
        self.assertFalse(any("Buyback offer" in m.value for m in self.ui.markdown))
        open_item(self.ui, "REC-003")
        self.assertTrue(any("Retail price" in m.value for m in self.ui.markdown))

    def test_wrong_label_and_ticket_shortcuts_keep_the_received_component(self):
        self.assertEqual(self.field("text_input", "Article number on label").value, "")
        self.scan("70286645")
        self.assertEqual(self.ui.session_state.loaded_case, self.case)
        self.assertNotIn("Add photos", [w.label for w in self.ui.button])
        self.assertTrue(any("differs from" in e.value for e in self.ui.error))
        self.ui.button(key="nav_5").click().run()
        self.click("Go to product matching")
        self.scan("60205428")
        self.ui.button(key="nav_5").click().run()
        self.click("Go to fittings count")
        self.click("Continue without a fittings list")
        self.assertEqual(self.ui.session_state.selected_route, "hold_for_inspection")
        self.click("Review inspection order")

        self.click("Save draft")
        self.click("Send to inspection")
        order = self.store.open_for_case(self.case)
        self.assertEqual((order["route_id"], order["status"]), ("hold_for_inspection", "approved"))
        self.assertEqual(self.store.allocations(order["ticket_id"]), [])
        self.click("Open in Team work orders")
        self.assertTrue(any("still need attention" in e.value for e in self.ui.info))

    def test_scan_each_physical_item_and_reject_invalid_paste(self):
        for _ in range(2):
            self.click("Scan new item")
            self.field("text_input", "Article number").set_value("60205428, bad").run()
            self.assertNotIn("Confirm match", [b.label for b in self.ui.button])
            self.field("text_input", "Article number").set_value("60205428").run()
            self.field("radio", "Item source").set_value("internal_recovery").run()
            self.click("Confirm match")
        rows = [r for r in self.store.intake_components() if r.get("registered_by") == "test-staff"]
        self.assertEqual([r["article_id"] for r in rows], ["602.054.28"] * 2)
        self.assertEqual(len({r["case_id"] for r in rows}), 2)

    def test_photo_removal_and_leaving_the_page_are_distinct(self):
        self.scan("60205428")
        self.click("2 · Photos & condition")
        image = (ROOT / "data/catalogue/602.054.28.jpg").read_bytes()
        upload = ("edge.jpg", image, "image/jpeg")
        self.field("file_uploader", "Choose item or damage photos").set_value([upload]).run()
        self.field("file_uploader", "Choose item or damage photos").set_value([]).run()
        self.assertEqual(self.ui.session_state.photos, {})
        self.field("file_uploader", "Choose item or damage photos").set_value([upload]).run()
        self.click("Check fittings")
        self.ui.button(key="nav_2").click().run()
        self.assertEqual(self.ui.session_state.photos["Album photo 1"]["bytes"], image)
        self.click("Remove Album photo 1")
        self.assertEqual(self.ui.session_state.photos, {})

    def test_fresh_intake_photo_staff_checks_disclosure_and_approval(self):
        self.scan("60205428")
        self.click("2 · Photos & condition")
        raw = (ROOT / "data/catalogue/602.054.28.jpg").read_bytes()
        self.field("file_uploader", "Choose item or damage photos").set_value([("edge.jpg", raw, "image/jpeg")]).run()
        self.field("selectbox", "Defect").select("chip")
        self.field("text_input", "Location").set_value("Upper edge")
        self.assertNotIn("Observed by", [field.label for field in self.ui.text_input])
        self.assertNotIn("How did you check?", [w.label for w in self.ui.selectbox])
        self.field("multiselect", "Link existing photos (optional)").set_value(["Album photo 1"])
        self.field("file_uploader", "Upload supporting photos (optional)").set_value([("detail.jpg", raw, "image/jpeg")])
        self.click("Save observation")
        findings = {
            "component_scope": "Simulated receipt contains only the VEDDINGE front; no runners or drawer body.",
            "edge_and_core": "Simulated edge inspection found a shallow chip, a sound core and no sharp projection.",
            "mounting_face": "Simulated check found intact attachment holes and no splitting on the reverse.",
        }
        for check in self.store.photo_evidence(self.case)["checks"]:
            self.field("selectbox", "Condition check").select(check["id"]).run()
            self.assertNotIn("Recorded by", [field.label for field in self.ui.text_input])
            self.field("text_area", "What did you check and find?").set_value(findings[check["requirement"]])
            self.field("radio", "Check result").set_value("verified")
            self.click("Record check finding")
            self.assertTrue(any("Finding saved · Checked and OK" in info.value for info in self.ui.info))
        self.assertNotIn("Choose an action for this item", [r.label for r in self.ui.radio])
        self.assertNotIn("Save item assignments", [b.label for b in self.ui.button])
        self.field("text_area", "Anything else the next staff member needs to know?").set_value("Finish inspected in daylight.")
        self.click("Save handover note")
        self.click("Confirm grade")
        self.click("Check fittings")
        self.click("Continue without a fittings list")
        self.assertNotIn("Condition check", [w.label for w in self.ui.selectbox])
        packet = self.store.photo_evidence(self.case)
        self.assertTrue(all(c["findings"][-1]["employee"] == "test-staff" for c in packet["checks"]))
        note, = packet["manual_notes"]
        self.assertEqual((note["employee"], note["note"]), ("test-staff", "Finish inspected in daylight."))
        observation = packet["assessments"][-1]["defects"][0]
        self.assertEqual(set(observation["supporting_photos"]), {"Album photo 1", "Supporting photo 1 · detail.jpg"})
        self.assertEqual(self.store.archived_photo(observation["evidence_ref"]["sha256"]), raw)
        self.ui.radio[0].set_value("sell_without_repair").run()

        self.click("Continue to hand off")
        self.assertTrue(any("Buyer label" in m.value for m in self.ui.markdown))
        self.click("Save draft")
        self.click("Send to Circular Hub")
        order = self.store.open_for_case(self.case)
        self.assertEqual((order["route_id"], order["status"]), ("sell_without_repair", "approved"))
        self.assertIsNone(self.ui.session_state.get(f"queue_ticket_{self.case}"))
        self.assertTrue(any(order["ticket_id"] in c.value for c in self.ui.caption))
        self.assertEqual(order["review"]["buyer_disclosure"]["confirmed_by"], "test-staff")
        self.assertTrue(any("Album photo 1" in line for line in order["review"]["buyer_disclosure"]["statements"].values()))
        self.assertEqual(self.store.allocations(order["ticket_id"]), [])
