"""The workbench opens a task. The item list resumes each physical registration."""
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from recovery.tickets import TicketStore


ROOT = Path(__file__).resolve().parents[1]


class ReadyGalleryTests(unittest.TestCase):
    def test_same_article_and_short_id_do_not_share_resume_targets(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, RECOVERY_OFFLINE="1"):
            root = Path(folder)
            shutil.copy(ROOT / "app.py", root)
            # Exercise the unavailable-image branch even when the live catalogue is complete.
            shutil.copytree(ROOT / "data", root / "data", ignore=shutil.ignore_patterns("802.055.02.jpg"))
            store = TicketStore(root / "var/recovery.db", root)
            targets = {}
            for receipt, step, article in (("IN-a0001234", 0, "004.735.46"), ("IN-b0001234", 2, "004.735.46"),
                                           ("IN-c00010a9", 0, "802.055.02")):
                item = store.receive([article], intake_id=receipt, confirmed=True, registered_by="gallery")[0]
                progress = dict(step=step, matched=True, confirmed=False, counts=[], notes="", prices={}, route=None)
                store.save_progress(item["case_id"], "gallery", {}, progress)
                targets[item["case_id"]] = (step, article)

            desk = AppTest.from_file(str(root / "app.py"))
            desk.session_state.staff_account = "gallery"
            desk.run()
            queued = [b for b in desk.button if b.key and b.key.startswith("resume_")]
            self.assertEqual({b.key[7:] for b in queued}, set(targets))
            self.assertIn("Continue working (3)", [h.value for h in desk.subheader])
            for case_id in targets:
                if "1234" in case_id:
                    self.assertTrue(any(case_id in c.value for c in desk.caption))
            current = queued[0]
            current_id = current.key.removeprefix("resume_")
            target = targets[current_id]
            self.assertEqual({button.label for button in queued}, {"Review item condition"})
            if target[1] == "802.055.02":
                self.assertIn("Catalogue photo unavailable", [w.value for w in desk.caption])
            current.click().run()
            self.assertEqual((desk.session_state.loaded_case, desk.session_state.step), (current_id, 2))
            self.assertTrue(desk.session_state.checks_first)
            desk.button(key="global_home").click().run()
            next(b for b in desk.button if b.label == "View all my items").click().run()
            self.assertEqual(desk.radio(key="item_scope").value, "All items")
            self.assertEqual({b.key[7:] for b in desk.button if b.key and b.key.startswith("resume_")}, set(targets))
            desk.radio(key="item_scope").set_value("To continue").run()
            desk.text_input(key="item_query").set_value("ALEX").run()
            for case_id, (step, article) in targets.items():
                if article != "004.735.46":
                    continue
                with self.subTest(case=case_id):
                    self.assertTrue(any(case_id in c.value for c in desk.caption))
                    desk.button(key="resume_" + case_id).click().run()
                    self.assertFalse(list(desk.exception))
                    self.assertEqual((desk.session_state.loaded_case, desk.session_state.step), (case_id, step))
                    desk.button(key="global_history").click().run()
                    self.assertEqual(desk.radio(key="item_scope").value, "To continue")
                    self.assertEqual(desk.text_input(key="item_query").value, "ALEX")

    def test_paged_list_restores_position_and_search_accepts_displayed_short_id(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, RECOVERY_OFFLINE="1"):
            root = Path(folder)
            shutil.copy(ROOT / "app.py", root)
            shutil.copytree(ROOT / "data", root / "data")
            store = TicketStore(root / "var/recovery.db", root)
            for number in range(12):
                store.receive(["004.735.46"], intake_id=f"IN-item{number:04d}", confirmed=True, registered_by="staff")
            desk = AppTest.from_file(str(root / "app.py"))
            desk.session_state.staff_account = "staff"
            desk.run()
            self.assertEqual(len([b for b in desk.button if b.key and b.key.startswith("resume_")]), 12)
            desk.button(key="resume_IN-item0000-C01").click().run()
            self.assertEqual(desk.session_state.loaded_case, "IN-item0000-C01")
            self.assertEqual(desk.session_state.step, 2)
            desk.button(key="global_history").click().run()
            desk.selectbox(key="item_list_page").select(2).run()
            rows = [b for b in desk.button if b.key and b.key.startswith("resume_")]
            self.assertEqual(len(rows), 2)
            rows[0].click().run()
            desk.button(key="global_history").click().run()
            self.assertEqual(desk.selectbox(key="item_list_page").value, 2)
            desk.text_input(key="item_query").set_value("0008 · C01").run()
            self.assertEqual([b.key for b in desk.button if b.key and b.key.startswith("resume_")],
                             ["resume_IN-item0008-C01"])
            desk.text_input(key="item_query").set_value("00473546").run()
            self.assertEqual(desk.selectbox(key="item_list_page").value, 1)
            self.assertFalse(list(desk.exception))
