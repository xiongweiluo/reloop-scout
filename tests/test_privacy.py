"""External model access requires an explicit backend selection."""
import json
import os
import unittest
from unittest.mock import patch

from recovery import llm
from recovery.codex import infer


class ModelPrivacyTests(unittest.TestCase):
    @patch("recovery.llm.shutil.which", return_value="/example/codex")
    def test_default_ignores_existing_credentials_and_cli(self, _which):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "fixture", "OPENAI_MODEL": "fixture"}, clear=True):
            self.assertTrue(llm.offline_mode())
            self.assertIsNone(llm.api_key())
            self.assertFalse(llm.photo_model_available())
            with self.assertRaises(llm.AgentUnavailable):
                llm._client()
            with self.assertRaises(RuntimeError):
                infer("Sample", None, ".")

    @patch("recovery.llm.shutil.which", return_value="/example/codex")
    def test_api_mode_never_falls_back_to_cli(self, _which):
        with patch.dict(os.environ, {"RECOVERY_MODEL_BACKEND": "api"}, clear=True):
            self.assertFalse(llm.photo_model_available())
            with self.assertRaises(RuntimeError):
                infer("Sample", None, ".")
            os.environ["OPENAI_API_KEY"] = "fixture"
            self.assertFalse(llm.photo_model_available())
            os.environ["OPENAI_MODEL"] = "fixture"
            self.assertTrue(llm.photo_model_available())
            os.environ["RECOVERY_OFFLINE"] = "1"
            self.assertFalse(llm.photo_model_available())

    def test_practice_cards_cannot_read_external_or_private_files(self):
        from recovery.case_evaluation import load_cards
        for path in ("../.env", "https://example.com/image.jpg", "/tmp/private.jpg", "catalogue/../private.jpg"):
            with self.subTest(path=path), patch("pathlib.Path.read_text", return_value=json.dumps([{"id": "01", "photo": path}])):
                with self.assertRaisesRegex(ValueError, "local catalogue"):
                    load_cards()
