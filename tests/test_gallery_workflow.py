"""Local gallery and operational regressions. No network or model credentials required."""

import base64
import json
import shutil
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
import os
from unittest.mock import patch

from evaluator.grade import prepare_grading
from experiments.vision import run_card
from recovery.case_evaluation import CARD_DIR, agent_answer, load_cards
from recovery.gallery import complete, load_photos
from recovery.evaluation_ui import show_card
from recovery.study import finish, start


class GalleryTests(unittest.TestCase):
    @patch.dict(os.environ, RECOVERY_MODEL_BACKEND="api", OPENAI_MODEL="fixture")
    def test_all_sample_images_match_employee_agent_and_formal_inputs(self):
        for card, count in zip(load_cards("gallery").values(), [2, 2, 3, 2, 2], strict=True):
            with self.subTest(case=card["id"]):
                audit = {}
                images = load_photos(card, CARD_DIR, audit)
                self.assertTrue(complete(card, audit))
                self.assertEqual(len(images), count)
                with patch("recovery.evaluation_ui.st"), patch("recovery.evaluation_ui.zoom_image") as show_photo:
                    self.assertEqual(show_card(card), audit)
                    self.assertEqual([call.args[0] for call in show_photo.call_args_list], images)
                    self.assertEqual([call.args[1] for call in show_photo.call_args_list],
                                     [entry["label"] for entry in audit["photos"]])
                with patch("recovery.case_evaluation._client") as client:
                    create = client.return_value.responses.create
                    create.return_value.output_text = "Recorded observations."
                    agent_answer(card)
                    request = create.call_args.kwargs["input"][0]["content"]
                    payloads = [r["image_url"] for r in request if r["type"] == "input_image"]
                    self.assertEqual([base64.b64decode(p.split(",")[1]) for p in payloads], images)
                    self.assertEqual([r["text"] for r in request[1::2]], [p["label"] for p in card["photos"]])
                def transport(prompt, paths, directory):
                    self.assertEqual([p.read_bytes() for p in paths], images)
                    self.assertNotIn("kleinanzeigen", prompt)
                    self.assertNotIn("sha256", prompt)
                    return "Photo observations", {}
                with patch("experiments.vision.infer", side_effect=transport):
                    receipt = run_card(card, "regression")
                self.assertEqual(receipt["status"], "submitted")
                self.assertEqual(receipt["photos"], audit["photos"])

    def test_changed_question_or_image_order_cannot_reuse_an_older_free_answer(self):
        card = load_cards("gallery")["G03"]
        with patch("experiments.vision.infer", return_value=("Fixture answer", {})):
            baseline = run_card(card, "regression")
        from evaluator.calibrated import material
        with self.assertRaisesRegex(ValueError, "grading deck"):
            material(baseline, {**card, "question": "Different grading question"})
        with patch("experiments.vision.infer") as model:
            for changes in ({"question": "Different decision?"}, {"photos": list(reversed(card["photos"]))}):
                result = run_card({**card, **changes}, "regression", paired_with=baseline, release=True)
                self.assertEqual(result["status"], "failed")
            model.assert_not_called()

    def test_missing_or_corrupt_view_records_all_positions_and_suppresses_model(self):
        card = load_cards("gallery")["G03"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for photo in card["photos"][1:]:
                dest = root / photo["path"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(CARD_DIR / photo["path"], dest)
            dest.write_bytes(b"changed bytes")
            with patch("experiments.vision.infer") as model:
                result = run_card(card, "regression", photo_root=root)
                model.assert_not_called()
            self.assertEqual(result["status"], "failed")
            self.assertEqual([r["status"] for r in result["photos"]], ["unavailable", "decoded", "unavailable"])

    def test_timed_human_gallery_receipt_and_separate_scoring(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "study.db"
            trial = start(db, "employee", 0, "G04", "regression")
            audit = {}
            load_photos(load_cards("gallery")["G04"], CARD_DIR, audit)
            with self.assertRaises(ValueError):
                finish(db, trial["receipt"], "Decision", "Viewed", {})
            finish(db, trial["receipt"], "Inspect both components", "Viewed", audit)
            row, reference = prepare_grading(db, trial["receipt"])
            self.assertEqual((row["case_id"], len(reference["criteria"])), ("G04", 3))
            with closing(sqlite3.connect(db)) as conn, conn:
                saved = conn.execute("SELECT details FROM submission_metrics").fetchone()[0]
            self.assertEqual(json.loads(saved)["photos"], audit["photos"])
