import os
import shutil
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from tests.staff_session import finish_photo_review, open_item
from recovery.tickets import TicketStore
from recovery.photo_review_ui import finding_groups


ROOT = Path(__file__).resolve().parents[1]


class ReceivingFlowTests(unittest.TestCase):
    def test_matching_observations_keep_both_photo_references_and_respect_ownership(self):
        mark = dict(type="chip", location="Upper edge", note="Finish chipped")
        defects = [dict(mark, photo_label=label) for label in ("Front", "Close-up 1")]
        self.assertEqual(finding_groups(defects), [[0, 1]])
        self.assertEqual(finding_groups(defects, ["this component", "background"]), [[0], [1]])

    def test_correct_photo_candidate_and_review_before_saving(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copy(ROOT / "app.py", folder)
        shutil.copytree(ROOT / "data", folder / "data")
        self.enterContext(patch.dict(os.environ, RECOVERY_OFFLINE="1"))
        self.enterContext(patch("recovery.receiving.photo_candidates",
                                return_value=(["702.866.45", "202.758.14"], "Test suggestions")))
        self.enterContext(patch("recovery.llm.photo_model_available", return_value=True))
        model = self.enterContext(patch("recovery.llm.assess_photos", return_value={
            "summary": "Two possible marks.", "release_version": 2,
            "photo_quality": "Retake Item photo closer to the edge.",
            "checks": [dict(unknown="Stain depth", request="Inspect the stained surface", finding_indices=[0],
                            pass_when="Finish intact", decision="Hold if damaged", requirement="other"),
                       dict(unknown="Scratch depth", request="Inspect the scratched edge", finding_indices=[1],
                            pass_when="Edge intact", decision="Hold if damaged", requirement="other")],
            "defects": [dict(type="stain", location="top", photo_label="Item photo", note="Possible stain"),
                        dict(type="scratch", location="side", photo_label="Item photo", note="Surface mark")],
        }))
        app = AppTest.from_file(str(folder / "app.py"))
        app.session_state["staff_account"] = "test-staff"
        app.run()
        self.assertIsNone(app.session_state.loaded_case)
        next(b for b in app.button if b.label == "Scan new item").click().run()
        self.assertIn("Identify furniture", [w.value for w in app.header])
        next(w for w in app.radio if w.label == "Identification method").set_value("Furniture photo").run()
        raw = (folder / "data/catalogue/202.758.14.jpg").read_bytes()
        next(w for w in app.file_uploader if w.label == "Furniture photo").set_value(("item.jpg", raw, "image/jpeg")).run()
        picker = next(w for w in app.radio if w.label == "Suggested products")
        self.assertIsNone(picker.value)
        self.assertNotIn("Confirm match", [w.label for w in app.button])
        picker.set_value("202.758.14").run()
        store = TicketStore(folder / "var/recovery.db", folder)
        self.assertEqual(store.intake_components(), [])
        self.assertTrue(next(w for w in app.button if w.label == "Confirm match").disabled)
        next(w for w in app.radio if w.label == "Item source").set_value("internal_recovery").run()
        next(w for w in app.button if w.label == "Confirm match").click().run()
        self.assertFalse(list(app.exception))
        item = app.session_state.loaded_case
        self.assertEqual(store.intake_components()[0]["article_id"], "202.758.14")
        self.assertEqual(app.session_state.photos["Item photo"]["bytes"], raw)
        self.assertEqual(app.session_state.step, 2)
        self.assertIsNone(store.photo_evidence(item))
        model.assert_not_called()
        finish = Event()
        self.addCleanup(finish.set)

        def delayed_review(*args, **kwargs):
            if not finish.wait(15):
                raise TimeoutError("The fitting check did not finish")
            return model.return_value

        model.side_effect = delayed_review
        next(w for w in app.button if w.label == "Run AI photo review").click().run()
        next(w for w in app.button if w.label == "Check fittings").click().run()
        self.assertEqual(app.session_state.step, 3)
        next(w for w in app.number_input if w.label == "Missing").set_value(1).run()
        finish.set()
        finish_photo_review(app)
        self.assertEqual(app.session_state.step, 3)
        self.assertEqual(next(w.value for w in app.number_input if w.label == "Missing"), 1)
        app.button(key="nav_2").click().run()
        self.assertIn("**Scratch · side**", [w.value for w in app.markdown])
        self.assertNotIn("Photos & condition", [w.value for w in app.header])
        self.assertIn("Retake Item photo closer to the edge.", [w.value for w in app.info])
        self.assertNotIn("Check first", [w.value for w in app.caption])
        def decisions():
            return [w for w in app.radio if w.label == "Review finding"]
        self.assertIsNone(decisions()[0].value)
        self.assertTrue(app.button(key="save_photo_findings").disabled)
        decisions()[0].set_value("Dismiss").run()
        # A new browser session must restore the pending review, including employee edits.
        app = AppTest.from_file(str(folder / "app.py"))
        app.session_state["staff_account"] = "test-staff"
        app.run()
        app.button(key="resume_" + item).click().run()
        self.assertEqual([d.value for d in decisions()], ["Dismiss", "Keep"])
        app.button(key="nav_4").click().run()
        self.assertNotIn("Start release checks", [button.label for button in app.button])
        next(button for button in app.button if button.label == "Review photo findings").click().run()
        self.assertEqual([d.value for d in decisions()], ["Dismiss", "Keep"])
        decisions()[1].set_value("Edit").run()
        self.assertEqual(next(w.value for w in app.selectbox if w.label == "Finding type"), "scratch")
        next(w for w in app.text_input if w.label == "Damage note").set_value("Shallow scratch").run()
        decisions()[1].set_value("Keep").run()
        next(w for w in app.selectbox if w.label == "Defect").select("dent")
        next(w for w in app.text_input if w.label == "Location").set_value("Drawer edge")
        next(w for w in app.text_input if w.label == "Note").set_value("Small dent")
        next(w for w in app.button if w.label == "Add to this review").click().run()
        self.assertIsNone(store.photo_evidence(item))
        next(w for w in app.button if w.label == "Save 2 findings").click().run()
        packet = store.photo_evidence(item)
        self.assertIn("Retake Item photo closer to the edge.", [w.value for w in app.info])
        saved = packet["assessments"][-1]["defects"]
        self.assertEqual([(d["type"], d["note"], d["photo_label"]) for d in saved],
                         [("scratch", "Shallow scratch", "Item photo"), ("dent", "Small dent", "")])
        self.assertEqual(saved[1]["source"], "staff_report")
        self.assertEqual(saved[1]["evidence_ref"]["employee"], "test-staff")
        requests = [c["request"] for c in packet["checks"]]
        self.assertNotIn("Inspect the scratched edge", requests)
        self.assertTrue(any(c.get("catalogue_condition") for c in packet["checks"]))
        self.assertNotIn("Inspect the stained surface", requests)
        self.assertTrue(all(c["status"] == "pending" for c in packet["checks"]))
        next(w for w in app.button if w.label == "Check fittings").click().run()
        self.assertEqual(next(w.value for w in app.number_input if w.label == "Missing"), 1)
        next(w for w in app.button if w.label == "Confirm count and continue").click().run()
        self.assertNotIn("Send to inspection", [w.label for w in app.button])
        next(w for w in app.button if w.label == "Review inspection order").click().run()
        self.assertEqual(app.session_state.step, 5)
        self.assertIsNone(store.open_for_case(item))
        next(w for w in app.button if w.label == "Send to inspection").click().run()
        self.assertFalse(list(app.exception))
        self.assertEqual(store.open_for_case(item)["review"]["inspection"]["missing_qty"]["101339"], 1)
        model.assert_called_once()

    def test_reopen_two_receipts_of_same_model_before_condition_review(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copy(ROOT / "app.py", root)
        shutil.copytree(ROOT / "data", root / "data")
        self.enterContext(patch.dict(os.environ, RECOVERY_OFFLINE="1"))
        article = "202.758.14"
        self.enterContext(patch("recovery.receiving.photo_candidates", return_value=([article], "Catalogue match")))
        app = AppTest.from_file(str(root / "app.py"))
        app.session_state["staff_account"] = "tester"
        app.run()

        def click(label):
            next(w for w in app.button if w.label == label).click().run()
            self.assertFalse(list(app.exception))

        click("Scan new item")
        records = {}
        for fixture in ("202.758.14.jpg", "702.866.45.jpg"):
            raw = (root / "data/catalogue" / fixture).read_bytes()
            next(w for w in app.radio if w.label == "Identification method").set_value("Furniture photo").run()
            next(w for w in app.file_uploader if w.label == "Furniture photo").set_value((fixture, raw, "image/jpeg")).run()
            next(w for w in app.radio if w.label == "Suggested products").set_value(article).run()
            next(w for w in app.radio if w.label == "Item source").set_value("customer_buyback").run()
            click("Confirm match")
            receipt = app.session_state.loaded_case
            records[receipt] = raw
            self.assertEqual(app.session_state.article_id, article)
            click("Check fittings")
            self.assertEqual(app.session_state.loaded_case, receipt)
            click("Scan new item")
        self.assertEqual(len(records), 2)
        app.button(key="global_history").click().run()
        self.assertNotIn("Unassigned and sample items", [w.label for w in app.expander])
        self.assertNotIn("Select an item", [w.label for w in app.selectbox])
        self.assertTrue(all("resume_" + receipt in {b.key for b in app.button} for receipt in records))
        self.assertIsNone(app.session_state.loaded_case)

        extra = (root / "data/catalogue/004.735.46.jpg").read_bytes()
        for receipt, raw in records.items():
            open_item(app, receipt)
            self.assertEqual(app.session_state.loaded_case, receipt)
            self.assertEqual(app.session_state.photos["Item photo"]["bytes"], raw)
            self.assertNotIn("Album photo 1", app.session_state.photos)
            app.button(key="nav_2").click().run()
            album = next(w for w in app.file_uploader if w.label == "Choose item or damage photos")
            self.assertNotIn("Tag new photos (optional)", [w.label for w in app.segmented_control])
            album.set_value([("detail.jpg", extra, "image/jpeg")]).run()
            self.assertEqual(app.session_state.photos["Album photo 1"]["bytes"], extra)
            click("Album photo 1")
            self.assertNotIn("Edit photo tag", [w.label for w in app.button])
            click("Scan new item")
            open_item(app, receipt)
            self.assertEqual(app.session_state.photos["Album photo 1"]["bytes"], extra)
            self.assertEqual(app.session_state.photos["Item photo"]["bytes"], raw)
            app.button(key="nav_2").click().run()
            click("Album photo 1")
            album = next(w for w in app.file_uploader if w.label == "Choose item or damage photos")
            album.set_value([("second.jpg", raw, "image/jpeg")]).run()
            self.assertEqual(app.session_state.photos["Album photo 1"]["bytes"], extra)
            self.assertEqual(set(app.session_state.photos), {"Item photo", "Album photo 1"})
            second_detail = (root / "data/catalogue/006.199.02.jpg").read_bytes()
            album = next(w for w in app.file_uploader if w.label == "Choose item or damage photos")
            album.set_value([("second-detail.jpg", second_detail, "image/jpeg")]).run()
            self.assertEqual(app.session_state.photos["Album photo 2"]["bytes"], second_detail)
            click("Scan new item")
