import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.staff_session import finish_photo_review, open_item, open_team_order, send_button, staff_app

from recovery.llm import _dispatch, _instructions
from recovery.tickets import TicketStore


ROOT = Path(__file__).resolve().parents[1]


class RecoveryDeskTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        shutil.copy(ROOT / "app.py", self.root / "app.py")
        shutil.copytree(ROOT / "data", self.root / "data")
        self.store = TicketStore(self.root / "var" / "recovery.db", self.root)
        key = patch.dict(os.environ, {"OPENAI_API_KEY": "", "RECOVERY_MODEL_BACKEND": "offline"})
        key.start()
        self.addCleanup(key.stop)
        self.app = staff_app(str(self.root / "app.py"), default_timeout=10).run()
        open_item(self.app, "REC-001")
        self.click("Match product")
        self.click("Confirm match")
        self.click("2 · Photos & condition")

    def send(self):
        self.click(send_button(self.app).label)

    def team(self):
        self.click("Open in Team work orders")

    def choose(self, route=None):
        radio = next(r for r in self.app.radio if str(r.key or "").startswith(("route_", "reassess_")))
        radio.set_value(route or self.app.session_state["recommended_route"]).run()

    def confirm_valuation(self, offer=None, reason="Store exception for this test"):
        # These pricing scenarios exercise a customer intake in the disposable catalogue.
        path = self.root / "data/cases.json"
        cases = json.loads(path.read_text())
        next(c for c in cases if c["case_id"] == "REC-001")["origin"] = "customer_buyback"
        path.write_text(json.dumps(cases))
        self.app.button(key="nav_2").click().run()
        case, epoch = self.app.session_state["loaded_case"], self.app.session_state["epoch"]
        grade = self.app.radio(key=f"grade_{epoch}_{case}").value
        if offer is not None:
            self.app.number_input(key=f"offer_{epoch}_{case}_{grade}").set_value(offer).run()
            reasons = [w for w in self.app.text_input if w.label == "Reason for this offer"]
            if reasons:
                reasons[0].set_value(reason).run()
        self.click("Confirm grade and offer")

    def click(self, label):
        button = next(button for button in self.app.button if button.label == label)
        if label == "Continue to hand off" and button.disabled and self.app.session_state["step"] == 4:
            self.choose()
            button = next(button for button in self.app.button if button.label == label)
        self.assertFalse(button.disabled, label)
        button.click().run()
        if label == "Run AI photo review":
            finish_photo_review(self.app)
        self.assertFalse(list(self.app.exception), label)

    def confirm_parts(self, photos=None):
        case = self.app.session_state["loaded_case"]
        packet = self.store.photo_evidence(case) or self.store.start_staff_checks(
            case, self.app.session_state["article_id"], photos or {}, 0)
        for check in packet["checks"]:
            packet = self.store.record_check(case, check["id"], "verified", "Fixture inspector",
                                             "Physical check recorded for " + check["requirement"], packet["revision"])
        self.app.run()
        self.click("Check fittings")
        self.click("Confirm count and continue")

    def confirm_revised_count(self):
        self.click("Confirm count and continue")
        self.assertEqual(self.app.session_state.step, 2)
        packet = self.store.photo_evidence(self.app.session_state.loaded_case)
        pending = [check for check in packet["checks"] if check["status"] == "pending"]
        self.assertEqual([c["requirement"] for c in pending], ["identity_fittings"])
        next(w for w in self.app.selectbox if w.label == "Condition check").select(pending[0]["id"]).run()
        next(w for w in self.app.text_area if w.label == "What did you check and find?").set_value(
            "Recounted installed parts and verified the updated replacement list.")
        next(w for w in self.app.radio if w.label == "Check result").set_value("verified")
        self.click("Record check finding")
        self.click("Check fittings")
        self.click("Confirm count and continue")

    def test_catalogue_switch_and_numbered_photos_use_the_selected_case(self):
        self.app.button(key="nav_1").click().run()
        self.assertNotIn("Confirm match", [b.label for b in self.app.button])
        self.assertFalse(list(self.app.file_uploader))
        self.assertEqual(self.app.session_state["loaded_case"], "REC-001")
        open_item(self.app, "REC-007")
        self.click("Match product")
        self.click("Confirm match")
        self.click("2 · Photos & condition")
        self.enterContext(patch.dict(os.environ, RECOVERY_PHOTO_GUIDANCE_ENABLED="0"))
        self.enterContext(patch("recovery.llm.photo_model_available", return_value=True))
        photos = [(self.root / "data" / "catalogue" / filename).read_bytes()
                  for filename in ("702.866.45.jpg", "004.735.46.jpg")]
        uploads = [(f"mark-{i}.jpg", raw, "image/jpeg") for i, raw in enumerate(photos, 1)]
        next(w for w in self.app.file_uploader if w.label == "Choose item or damage photos").set_value(uploads).run()
        report = {"summary": "Two views.", "defects": [], "checks": [], "release_version": 2}
        with patch("recovery.llm.assess_photos", return_value=report) as assess:
            self.click("Run AI photo review")
            self.click("Save 0 findings")
            self.assertEqual([p["label"] for p in assess.call_args.args[0]], ["Album photo 1", "Album photo 2"])
        source = self.store.photo_evidence("REC-007")["assessments"][-1]
        self.assertEqual(source["article"], "702.866.45")
        self.assertEqual(source["photos"], {f"Album photo {i}": hashlib.sha256(raw).hexdigest()
                                           for i, raw in enumerate(photos, 1)})
        self.assertIsNone(self.store.photo_evidence("REC-001"))
        self.click("Check fittings")
        self.click("Confirm count and continue")
        self.assertEqual(self.app.session_state.selected_route, "hold_for_inspection")

    def test_staff_can_revise_and_approve_a_draft(self):
        self.confirm_parts()

        self.click("Continue to hand off")
        self.click("Save draft")
        self.confirm_valuation(offer=6)
        self.app.button(key="nav_4").click().run()
        self.click("Continue to hand off")

        self.assertEqual(send_button(self.app).label, "Update and send")
        self.assertEqual(self.store.reserved_qty(), {})
        self.click("Update and send")
        saved = self.store.get("RT-001")
        self.assertEqual((saved["status"], saved["revision"], saved["estimated_revenue"]),
                         ("approved", 2, 17.97))
        self.assertEqual(saved["review"]["inspection"]["valuation"]["offer"], 6)
        self.assertEqual(self.store.reserved_qty(), {"101339": 2})
        self.team()
        self.click("Start repair")
        self.assertEqual(self.store.get("RT-001")["status"], "in_progress")
        self.assertEqual(self.store.reserved_qty(), {"101339": 2})
        self.assertTrue(next(b for b in self.app.button if b.label == "Complete repair and close order").disabled)
        next(w for w in self.app.checkbox if w.label.startswith("I inspected the repaired")).set_value(True).run()
        self.click("Complete repair and close order")
        self.assertEqual(self.store.get("RT-001")["status"], "closed")
        self.assertEqual(self.store.reserved_qty(), {})
        self.assertEqual(self.store.unavailable_qty(), {"101339": 2})
        self.assertIn("Completed · Clean and repair", [m.value for m in self.app.markdown])
        self.app = staff_app(str(self.root / "app.py")).run()
        open_item(self.app, "REC-001")
        self.assertIn("Work order complete", [heading.value for heading in self.app.header])
        self.assertNotIn("Match product", [button.label for button in self.app.button])
        self.assertIn("Match product", self.app.button(key="nav_1").label)
        self.click("View completed work order")
        self.assertIn("Completed · Clean and repair", [m.value for m in self.app.markdown])

    def test_inspection_draft_restores_unassessed_photos_after_refresh(self):
        photo = (self.root / "data/catalogue/202.758.14.jpg").read_bytes()
        next(w for w in self.app.file_uploader if w.label == "Choose item or damage photos").set_value(
            [("front.jpg", photo, "image/jpeg")]).run()
        self.click("Check fittings")
        self.click("Confirm count and continue")

        self.click("Review inspection order")
        self.click("Save draft")
        self.app = staff_app(str(self.root / "app.py")).run()
        open_item(self.app, "REC-001")
        self.click("Open this work order")
        self.assertEqual(self.app.session_state.photos["Album photo 1"]["bytes"], photo)
        self.click("Send to inspection")
        self.assertEqual(self.store.reserved_qty(), {})

    def test_staff_can_resume_a_saved_draft_with_its_chosen_action_and_photo(self):
        photo = (self.root / "data/catalogue/202.758.14.jpg").read_bytes()
        next(w for w in self.app.file_uploader if w.label == "Choose item or damage photos").set_value(
            [("front.jpg", photo, "image/jpeg")]).run()
        self.confirm_parts({"Album photo 1": self.store.archive_photo(photo)})
        self.app.radio[0].set_value("recycle").run()

        self.click("Continue to hand off")
        self.click("Save draft")
        saved = self.store.get("RT-001")["review"]
        self.assertEqual(saved["inspection"]["photos"]["Album photo 1"], hashlib.sha256(photo).hexdigest())
        self.app = staff_app(str(self.root / "app.py")).run()
        open_item(self.app, "REC-001")
        self.click("Open this work order")
        self.assertFalse(send_button(self.app).disabled)
        self.app.button(key="nav_4").click().run()
        self.assertEqual(self.app.radio[0].value, "recycle")
        self.click("Continue to hand off")

        self.send()
        self.assertEqual(self.store.get("RT-001")["review"], saved)
        self.app.button(key="nav_4").click().run()
        self.assertFalse(list(self.app.radio))
        self.click("Open work order")
        self.team()
        self.click("Start work")
        self.click("Complete work and close order")
        # The next assessment starts from the item again, after the team closed the order.
        open_item(self.app, "REC-001")
        self.app.button(key="nav_4").click().run()
        self.click("Go to product matching")
        self.click("Confirm match")
        self.app.button(key="nav_4").click().run()

        self.click("Go to fittings count")
        epoch = self.app.session_state.epoch
        self.assertEqual(self.app.number_input(key=f"miss_{epoch}_202.758.14_101339").value, 0)
        self.confirm_revised_count()

        self.click("Continue to hand off")
        self.click("Save draft")
        self.assertEqual(self.store.get("RT-002")["status"], "draft")
        self.assertEqual(self.store.get("RT-001")["status"], "closed")

    def test_revised_checklist_keeps_the_staff_count_across_steps(self):
        self.confirm_parts()

        self.click("Continue to hand off")
        self.click("Save draft")
        self.app.button(key="nav_3").click().run()
        self.assertTrue(self.app.session_state[f"check_saved_{self.app.session_state.epoch}"])
        self.app.number_input(key="miss_1_202.758.14_101339").set_value(3).run()
        self.assertFalse(self.app.session_state[f"check_saved_{self.app.session_state.epoch}"])
        self.confirm_revised_count()
        self.click("Continue to hand off")
        self.click("Save draft")
        self.send()
        self.assertEqual(self.store.get("RT-001")["revision"], 2)
        self.assertEqual(self.store.reserved_qty(), {"101339": 3})

    def test_filtered_queue_keeps_order_open_after_status_change(self):
        self.confirm_parts()
        self.click("Continue to hand off")
        self.send()
        self.app.button(key="global_orders").click().run()
        self.app.selectbox(key="team_queue_status").select("approved").run()
        self.app.text_input(key="team_queue_query").set_value("RT-001").run()
        self.app.button(key="pick_RT-001").click().run()
        self.click("Start repair")
        self.assertEqual(self.store.get("RT-001")["status"], "in_progress")
        self.assertTrue(any(b.label == "Complete repair and close order" for b in self.app.button))
        self.click("Back to work orders")
        self.assertEqual(self.app.selectbox(key="team_queue_status").value, "approved")
        self.assertEqual(self.app.text_input(key="team_queue_query").value, "RT-001")
        self.assertFalse(any(b.key == "pick_RT-001" for b in self.app.button))

    def test_reopened_repair_reserves_only_the_new_count(self):
        self.confirm_parts()
        self.click("Continue to hand off")
        self.send()
        self.team()
        self.click("Start repair")
        self.assertTrue(next(b for b in self.app.button if b.label == "Complete repair and close order").disabled)
        next(w for w in self.app.checkbox if w.label.startswith("I inspected the repaired")).set_value(True).run()
        self.click("Complete repair and close order")
        self.click("Reopen as draft")
        self.click("Open item")
        self.click("Go to fittings count")
        epoch = self.app.session_state.epoch
        self.assertEqual(self.app.number_input(key=f"miss_{epoch}_202.758.14_101339").value, 0)
        self.app.number_input(key=f"dmg_{epoch}_202.758.14_104321").set_value(1).run()
        self.confirm_revised_count()
        self.click("Continue to hand off")
        self.click("Save draft")
        self.assertEqual(self.store.reserved_qty(), {})
        self.app = staff_app(str(self.root / "app.py")).run()
        open_item(self.app, "REC-001")
        self.click("Open this work order")
        self.send()
        stock = [(r["part_id"], r["qty"], r["state"]) for r in self.store.allocations("RT-001")]
        self.assertEqual(stock, [("101339", 2, "consumed"), ("104321", 1, "reserved")])
        self.team()
        self.click("Cancel RT-001")
        cancelled = self.store.get("RT-001")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["history"][-1]["inventory"], [{"part_id": "104321", "qty": 1, "state": "released"}])
        self.assertEqual(self.store.reserved_qty(), {})
        self.assertEqual(self.store.unavailable_qty(), {"101339": 2})
        self.app = staff_app(str(self.root / "app.py")).run()
        open_item(self.app, "REC-001")
        self.click("View cancelled work order")
        self.team()
        self.assertIn("Returned to available stock on cancellation: 1 × Frame screw (104321)",
                      [notice.value for notice in self.app.success])
        self.click("Reopen as draft")
        self.click("Open item")
        self.click("Go to fittings count")
        history = self.app.table[0].value.set_index("Fitting")["Stock status"].to_dict()
        self.assertEqual(history, {"Wooden dowel · 101339": "Used", "Frame screw · 104321": "Returned to stock"})
        epoch = self.app.session_state.epoch
        self.assertEqual(self.app.number_input(key=f"dmg_{epoch}_202.758.14_104321").value, 0)
        self.assertEqual(self.store.unavailable_qty(), {"101339": 2})
        self.app.number_input(key=f"dmg_{epoch}_202.758.14_100372").set_value(1).run()
        self.confirm_revised_count()
        self.click("Continue to hand off")
        self.click("Save draft")
        self.send()
        self.team()
        self.click("Start repair")
        unavailable = self.store.unavailable_qty()
        self.assertTrue(next(b for b in self.app.button if b.label == "Complete repair and close order").disabled)
        next(w for w in self.app.checkbox if w.label.startswith("I inspected the repaired")).set_value(True).run()
        self.click("Complete repair and close order")
        self.assertIn("Recorded as used at completion: 1 × Bracket screw (100372)",
                      [notice.value for notice in self.app.success])
        self.assertEqual(self.store.reserved_qty(), {})
        self.assertEqual(self.store.unavailable_qty(), unavailable)
        self.assertEqual([(r["part_id"], r["qty"], r["state"]) for r in self.store.allocations("RT-001")],
                         [("101339", 2, "consumed"), ("104321", 1, "released"), ("100372", 1, "consumed")])

    def test_staff_crack_report_becomes_inspection_ticket(self):
        next(w for w in self.app.selectbox if w.label == "Defect").select("crack")
        next(w for w in self.app.text_input if w.label == "Location").set_value("side panel")
        self.click("Save observation")
        self.confirm_parts()
        self.assertEqual(self.app.session_state.selected_route, "hold_for_inspection")
        self.click("Review inspection order")
        self.click("Send to inspection")
        self.assertEqual(self.store.get("RT-001")["route_id"], "hold_for_inspection")
        self.assertFalse(any(w.proto.popover.label in ("Team work orders", "Ask assistant") for w in self.app.get("popover")))
        self.assertEqual(self.store.reserved_qty(), {})

    def test_inspection_failure_then_pass_and_staff_approval_after_refresh(self):
        next(w for w in self.app.selectbox if w.label == "Defect").select("crack")
        next(w for w in self.app.text_input if w.label == "Location").set_value("left panel")
        self.click("Save observation")
        self.confirm_parts()
        self.click("Review inspection order")
        self.click("Send to inspection")
        # Return in a fresh browser session. The held evidence lives in SQLite.
        self.app = staff_app(str(self.root / "app.py")).run()
        open_team_order(self.app, "RT-001")
        for outcome, findings in [("failed", "Panel movement detected."),
                                  ("passed", "All recorded concerns checked after corrective work.")]:
            next(w for w in self.app.text_area if w.label == "Inspection findings").set_value(findings)
            next(w for w in self.app.selectbox if w.label == "Inspection outcome").select(outcome)
            self.click("Record inspection result")
            ticket = self.store.get("RT-001")
            model_input = json.loads(_instructions(ticket["review"]["inspection"], ticket).split("Current inspection:\n", 1)[1])
            signed = model_input["work_order"]["latest_staff_inspection"]
            self.assertEqual((signed["inspector"], signed["outcome"], signed["note"]), ("test-staff", outcome, findings))
            self.assertEqual(ticket["history"][-1]["note"], findings)
            self.assertEqual(ticket["status"], "inspection" if outcome == "failed" else "reassessment")
            self.assertEqual(self.store.reserved_qty(), {})
        self.click("Open item")
        self.assertEqual(self.app.session_state.step, 4)
        self.assertIn("Clean and repair", self.app.radio[0].options)
        self.assertNotIn("Sell as-is", self.app.radio[0].options)
        self.click("Continue to hand off")
        self.assertEqual(send_button(self.app).label, "Update and send")
        self.click("Save draft")
        self.assertEqual(self.store.get("RT-001")["status"], "draft")
        self.send()
        self.assertEqual(self.store.get("RT-001")["route_id"], "clean_and_repair")
        self.assertEqual(self.store.reserved_qty(), {"101339": 2})

    def test_assistant_marks_price_dependent_reply_from_earlier_inputs(self):
        self.confirm_parts()
        self.app.toggle(key="show_assistant").set_value(True).run()
        self.confirm_valuation(offer=5)
        self.app.button(key="nav_4").click().run()
        self.app.run()

        def reply(messages, snapshot, catalog, store, *, evaluation):
            repair = next(route for route in evaluation["routes"] if route["id"] == "clean_and_repair")
            return f"Repair after buyback CHF {repair['after_buyback']:g}", []

        with patch.dict(os.environ, RECOVERY_MODEL_BACKEND="codex"), patch("recovery.llm.ask_agent", side_effect=reply) as model:
            self.app.run()
            self.click("Explain the recommendation")
            self.assertTrue(any("Repair after buyback CHF 6.97" in w.value for w in self.app.markdown))
            self.confirm_valuation(offer=10)
            self.assertTrue(any(w.label == "Earlier reply · inputs changed" for w in self.app.expander))
            self.click("Get updated recommendation")
            self.assertTrue(any("Repair after buyback CHF 1.97" in w.value for w in self.app.markdown))
            self.assertEqual(len(model.call_args.args[0]), 1)

    def test_agent_draft_can_be_approved_from_the_ticket_step(self):
        self.confirm_parts()

        # Capture exactly the case passed to the agent, without calling an external model.
        with patch.dict(os.environ, RECOVERY_MODEL_BACKEND="api", OPENAI_MODEL="fixture", OPENAI_API_KEY="fixture"), \
             patch("recovery.llm.ask_agent") as ask_agent:
            def request_draft(messages, snapshot, catalog, store, *, evaluation=None):
                result = _dispatch("create_ticket", '{"route_id":"clean_and_repair"}', snapshot, catalog, store)
                self.assertTrue(result["ok"])
                return "Draft saved.", ["create_ticket"]
            ask_agent.side_effect = request_draft
            self.app.toggle(key="show_assistant").set_value(True).run()
            self.app.run()
            question = next(field for field in self.app.text_input if field.label == "Question")
            question.set_value("Save a repair draft.")
            self.click("Send question")
        self.app.run()
        self.assertEqual(self.store.get("RT-001")["status"], "draft")
        self.click("Continue to hand off")
        self.send()
        self.assertEqual(self.store.reserved_qty(), {"101339": 2})
