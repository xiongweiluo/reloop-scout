import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from PIL import Image
from streamlit.testing.v1 import AppTest

from evaluator import grade
from recovery import case_evaluation as evaluation


class CaseEvaluationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "evaluation.db"
        self.cards = evaluation.load_cards()
        self.receipt = str(uuid4())

        self.enterContext(patch.dict(os.environ, RECOVERY_MODEL_BACKEND="api", OPENAI_MODEL="fixture"))

    def test_sample_photos_and_rubric(self):
        self.assertEqual(len(self.cards), 30)
        for key, card in self.cards.items():
            self.assertEqual(len(grade.sample_rubric(key)["criteria"]), 3)
            self.assertNotIn("criteria", card)
            with Image.open(evaluation.CARD_DIR / card["photo"]) as image:
                image.verify()

    def test_blind_agent_receives_one_card_and_matching_photo_only(self):
        with patch.object(evaluation, "_client") as client:
            create = client.return_value.responses.create
            create.return_value.output_text = "Inspect the joint."
            create.return_value.model = "simulation"
            for i in ("01", "03"):
                card = self.cards[i]
                self.assertEqual(evaluation.agent_answer(card), ("Inspect the joint.", "simulation"))
                request = create.call_args.kwargs
                self.assertNotIn("tools", request)
                self.assertEqual(len(request["input"]), 1)
                prompt, photo = request["input"][0]["content"]
                self.assertEqual(prompt["text"], "\n\n".join(card[k] for k in ("title", "intake", "photo_caption", "question")))
                self.assertEqual(base64.b64decode(photo["image_url"].split(",", 1)[1]),
                                 (evaluation.CARD_DIR / card["photo"]).read_bytes())

    def test_missing_submission_never_opens_any_answer_key(self):
        with patch.object(Path, "read_text", side_effect=AssertionError("Opened a key")):
            with self.assertRaisesRegex(ValueError, "No submitted answer"):
                grade.prepare_grading(self.db, self.receipt)
        with self.assertRaisesRegex(ValueError, "No submitted answer"):
            grade.record_grade(self.db, self.receipt, [1, 1, 1])

    def test_submission_retry_is_idempotent_and_answer_cannot_be_replaced(self):
        def send(_):
            evaluation.submit(self.db, self.receipt, "05", "Employee", "Hold for inspection.")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(send, range(2)))
        with self.assertRaisesRegex(ValueError, "locked"):
            evaluation.submit(self.db, self.receipt, "05", "Employee", "Replacement answer.")
        self.assertEqual(len(grade.results(self.db)), 1)
        row, key = grade.prepare_grading(self.db, self.receipt)
        self.assertEqual((row["case_id"], key["id"], row["answer"]), ("05", "05", "Hold for inspection."))
        for invalid in ([1, 2, 1], [1, 1], [True, 0, 1]):
            with self.assertRaises(ValueError):
                grade.record_grade(self.db, self.receipt, invalid)
        grade.record_grade(self.db, self.receipt, [1, 0, 1])
        with self.assertRaisesRegex(ValueError, "already been graded"):
            grade.record_grade(self.db, self.receipt, [0, 0, 0])
        self.assertEqual(json.loads(grade.results(self.db)[0]["points"]), [1, 0, 1])

    def test_grading_command_keeps_interrupted_work_pending_then_records_three_marks(self):
        evaluation.submit(self.db, self.receipt, "30", "Employee", "Document each module.")
        args = ["grade", "--db", str(self.db), self.receipt]
        output = StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(output):
            with patch("builtins.input", side_effect=["1", EOFError()]), self.assertRaises(SystemExit):
                grade.main()
            self.assertIsNone(grade.results(self.db)[0]["points"])
            with patch("builtins.input", side_effect=["1", "2", "1", "0"]):
                grade.main()
        self.assertIn("Case 30 · " + self.cards["30"]["title"], output.getvalue())
        self.assertIn("Score saved: 2/3.", output.getvalue())
        self.assertEqual(json.loads(grade.results(self.db)[0]["points"]), [1, 1, 0])

    def test_ui_employee_and_agent_submit_independently_without_reference_access(self):
        app_file = self.root / "app.py"
        app_file.write_text("from pathlib import Path\nfrom recovery.evaluation_ui import render\n"
                            "render(Path(__file__).with_name('evaluation.db'))")
        original = Path.read_text
        def participant_read(path, *args, **kwargs):
            if grade.REFERENCE_DIR in path.parents:
                raise AssertionError("Participant opened the evaluator key")
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", participant_read), patch.dict(os.environ, OPENAI_API_KEY="offline"), \
             patch("recovery.evaluation_ui.agent_answer", return_value=("Agent decision.", "offline")):
            app = AppTest.from_file(str(app_file)).run()
            app.selectbox[0].select("04").run()
            self.assertTrue(app.button[0].disabled)
            app.text_area[0].set_value("Employee decision.").run()
            app.button[0].click().run()
            self.assertEqual(len(app.success), 1)
            self.assertFalse(app.text_area)
            app.radio[0].set_value("Agent").run()
            app.button[0].click().run()
            self.assertFalse(list(app.exception))
            self.assertEqual(len(app.success), 1)
            self.assertNotIn("criteria", str(app.markdown))
            rows = grade.results(self.db)
            self.assertCountEqual([(r["case_id"], r["actor"], r["points"]) for r in rows],
                                  [("04", "Employee", None), ("04", "Agent", None)])
