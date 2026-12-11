import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.staff_session import open_item, staff_app

ROOT = Path(__file__).resolve().parents[1]


class DeskNavigationTests(unittest.TestCase):
    def test_default_session_opens_staff_desk_without_workspace_selector(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, RECOVERY_OFFLINE="1", PYTHON_DOTENV_DISABLED="1"):
            root = Path(tmp)
            shutil.copy(ROOT / "app.py", root)
            shutil.copytree(ROOT / "data", root / "data")
            app = staff_app(str(root / "app.py")).run()
            open_item(app, "REC-001")
            app.button(key="nav_2").click().run()
            self.assertNotIn("workspace", [widget.key for widget in app.selectbox])
            self.assertFalse(list(app.exception))
            self.assertEqual(app.session_state.loaded_case, "REC-001")
            self.assertEqual(app.session_state.step, 2)
            self.assertTrue(app.button(key="mobile_nav_2").disabled)
            app.button(key="mobile_nav_4").click().run()
            self.assertEqual(app.session_state.step, 4)
            self.assertFalse(list(app.exception))
