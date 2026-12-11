from pathlib import Path
from tempfile import TemporaryDirectory
import os
import shutil
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from recovery.signin import _demo_login_enabled
from recovery.tickets import TicketStore

ROOT = Path(__file__).resolve().parents[1]


class StaffSignInTests(unittest.TestCase):
    def test_credentials_gate_the_desk_and_sign_out_resets_the_session(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, RECOVERY_DEMO_LOGIN="0"):
            root = Path(folder)
            shutil.copy(ROOT / "app.py", root)
            shutil.copytree(ROOT / "data", root / "data")
            app = AppTest.from_file(str(root / "app.py"))
            app.secrets["staff_accounts"] = {"employee": "fixture-only"}
            app.run()
            self.assertFalse((root / "var/recovery.db").exists())
            app.text_input(key="staff_login_id").set_value("employee")
            app.text_input(key="staff_login_password").set_value("incorrect")
            app.button[0].click().run()
            self.assertIn("incorrect", app.error[0].value)
            self.assertFalse((root / "var/recovery.db").exists())
            app.text_input(key="staff_login_password").set_value("fixture-only")
            app.button[0].click().run()
            self.assertIn("Scan new item", [b.label for b in app.button])
            next(b for b in app.button if b.label == "Sign out").click().run()
            self.assertFalse(list(app.exception))
            self.assertFalse(app.selectbox)
            self.assertEqual(app.text_input[1].value, "")
            self.assertNotIn("loaded_case", app.session_state)

    def test_demo_is_opt_in_on_network_interfaces(self):
        with patch.dict(os.environ), patch("recovery.signin.st.get_option", return_value="0.0.0.0"):
            os.environ.pop("RECOVERY_DEMO_LOGIN", None)
            self.assertFalse(_demo_login_enabled())
            os.environ["RECOVERY_DEMO_LOGIN"] = "1"
            self.assertTrue(_demo_login_enabled())

    def test_local_default_accepts_an_unregistered_account_after_both_fields_are_filled(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ):
            os.environ.pop("RECOVERY_DEMO_LOGIN", None)
            root = Path(folder)
            shutil.copy(ROOT / "app.py", root)
            shutil.copytree(ROOT / "data", root / "data")
            app = AppTest.from_file(str(root / "app.py")).run()
            app.text_input(key="staff_login_id").set_value("demo-staff")
            app.button[0].click().run()
            self.assertIn("Enter your staff ID and password", app.error[0].value)
            app.text_input(key="staff_login_password").set_value("anything")
            app.button[0].click().run()
            self.assertFalse(list(app.exception))
            self.assertEqual(app.session_state.staff_account, "demo-staff")
            self.assertIn("Scan new item", [b.label for b in app.button])

    def test_personal_registrations_resume_and_handoff(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, RECOVERY_OFFLINE="1", RECOVERY_DEMO_LOGIN="0"):
            root = Path(folder)
            shutil.copy(ROOT / "app.py", root)
            shutil.copytree(ROOT / "data", root / "data")

            def login(account):
                app = AppTest.from_file(str(root / "app.py"))
                app.secrets["staff_accounts"] = {"staff-a": "test-a", "staff-b": "test-b"}
                app.run()
                app.text_input(key="staff_login_id").set_value(account)
                app.text_input(key="staff_login_password").set_value("test-" + account[-1])
                click(app, "Sign in")
                return app

            def click(app, label):
                next(b for b in app.button if b.label == label).click().run()
                self.assertFalse(list(app.exception))

            def register(app):
                click(app, "Scan new item")
                next(w for w in app.text_input if w.label == "Article number").set_value("20275814").run()
                next(w for w in app.radio if w.label == "Item source").set_value("internal_recovery").run()
                click(app, "Confirm match")
                return app.session_state.loaded_case

            first = login("staff-a")
            original = register(first)
            click(first, "Check fittings")
            next(w for w in first.number_input if w.label == "Missing").set_value(2).run()
            click(first, "Sign out")
            other = login("staff-b")
            second = register(other)
            self.assertNotEqual(original, second)
            click(other, "My items")
            self.assertNotIn("resume_" + original, [b.key for b in other.button])
            self.assertIn("resume_" + second, [b.key for b in other.button])
            resumed = login("staff-a")
            self.assertNotIn("resume_" + second, [b.key for b in resumed.button])
            resumed.button(key="resume_" + original).click().run()
            self.assertEqual(resumed.session_state.step, 3)
            self.assertEqual(next(w for w in resumed.number_input if w.label == "Missing").value, 2)
            click(resumed, "Confirm count and continue")
            click(resumed, "Review inspection order")
            click(resumed, "Send to inspection")
            click(resumed, "My items")
            self.assertIn("resume_" + original, [b.key for b in resumed.button])
            self.assertIn("Sent for inspection · awaiting result", " ".join(w.value for w in resumed.markdown))
            resumed.button(key="resume_" + original).click().run()
            self.assertFalse(list(resumed.exception))
            self.assertEqual((resumed.session_state.loaded_case, resumed.session_state.step), (original, 5))
            order = TicketStore(root / "var/recovery.db", root).open_for_case(original)
            self.assertEqual((order["status"], order["history"][-1]["employee"]), ("approved", "staff-a"))
