import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.staff_session import staff_app

from recovery.scanning import article_from_label


ROOT = Path(__file__).resolve().parents[1]


class LabelScanningTests(unittest.TestCase):
    def test_label_contents(self):
        for text in ("00473546", "004.735.46", "004 735 46",
                     "https://www.ikea.com/ch/en/p/alex-drawer-unit-white-00473546/?utm_source=label"):
            with self.subTest(text=text):
                self.assertEqual(article_from_label(text), "004.735.46")
        for text in ("", "7641234567890", "serial-00473546",
                     "https://example.com/ch/en/p/alex-00473546/", "https://ikea.com/?id=00473546",
                     "https://www.ikea.com/p/alex-12300473546/", "https://[bad"):
            with self.subTest(text=text):
                self.assertIsNone(article_from_label(text))

    def test_receive_scan_confirm_then_fall_back_to_manual_entry(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, RECOVERY_OFFLINE="1"):
            root = Path(tmp)
            shutil.copy(ROOT / "app.py", root)
            shutil.copytree(ROOT / "data", root / "data")
            events = {}
            with patch("recovery.scanning._scanner", side_effect=lambda key, **_: events.get(key)):
                app = staff_app(str(root / "app.py")).run()

                def click(label):
                    button = next(b for b in app.button if b.label == label)
                    self.assertFalse(button.disabled)
                    button.click().run()
                    self.assertFalse(list(app.exception))

                click("Scan new item")
                request = app.session_state.receipt_request
                events["scan_" + request] = {"id": "first", "text": "30326177"}
                app.run()
                self.assertEqual(app.text_input(key="number_" + request).value, "303.261.77")
                next(w for w in app.radio if w.label == "Item source").set_value("internal_recovery").run()
                click("Confirm match")
                self.assertEqual(app.session_state.step, 2)
                app.button(key="nav_1").click().run()
                self.assertNotIn("Confirm match", [b.label for b in app.button])
                self.assertFalse(list(app.file_uploader))
                self.assertNotIn("Article number on label", [w.label for w in app.text_input])
                click("2 · Photos & condition")
                self.assertEqual(app.session_state.step, 2)
