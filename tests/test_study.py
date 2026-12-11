import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evaluator.grade import results
from recovery.study import ARMS, assist, evaluation_db, finish, start


class TimedTrialsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, RECOVERY_MODEL_BACKEND="api", OPENAI_MODEL="fixture"))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "evaluation.db"

    def test_counterbalancing_and_no_second_exposure(self):
        for case_id in ("01", "02", "30"):
            arms = [
                start(self.db, f"p{n}", n, case_id, "formal")["arm"] for n in range(3)
            ]
            self.assertCountEqual(arms, ARMS)
        trial = start(self.db, "P0", 0, "01", "formal")
        with self.assertRaises(ValueError):
            start(self.db, "p0", 0, "01", "pilot")
        with self.assertRaises(ValueError):
            start(self.db, "p0", 1, "03", "formal")
        finish(self.db, trial["receipt"], "Request a close-up.", "Unavailable")
        with self.assertRaises(ValueError):
            start(self.db, "p0", 0, "01", "formal")

    def test_real_timer_starts_before_submit_and_survives_resume(self):
        with patch("recovery.study.time.time", return_value=100):
            trial = start(self.db, "p", 0, "01", "formal")
        with patch("recovery.study.time.time", return_value=155):
            self.assertEqual(start(self.db, "p", 0, "01", "formal")["started"], 100)
            finish(self.db, trial["receipt"], "Hold the item.", "Viewed")
        with evaluation_db(self.db) as conn:
            row = conn.execute("SELECT * FROM employee_trials").fetchone()
            self.assertEqual(row["completed"] - row["started"], 55)
            self.assertEqual(row["photo"], "Viewed")
        self.assertEqual(results(self.db)[0]["id"], trial["receipt"])
        with self.assertRaises(ValueError):
            finish(self.db, trial["receipt"], "Rewrite.", "Viewed")

    def test_offline_agent_assignment_does_not_start_the_clock(self):
        with patch("recovery.study.offline_mode", return_value=True):
            with self.assertRaisesRegex(ValueError, "Agent assistance"):
                start(self.db, "employee", 2, "G01", "regression")
        with evaluation_db(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM employee_trials").fetchone()[0], 0)

    def test_gallery_unavailable_does_not_discard_active_assistance(self):
        trial = start(self.db, "p", 2, "G01", "regression")
        with evaluation_db(self.db) as conn:
            conn.execute("UPDATE employee_trials SET assistance=?", ('{"status":"running","started":100}',))
        from recovery.case_evaluation import CARD_DIR, load_cards
        from recovery.gallery import load_photos
        audit = {}
        load_photos(load_cards("gallery")["G01"], CARD_DIR, audit)
        with patch("recovery.study.time.time", return_value=130), self.assertRaisesRegex(ValueError, "still running"):
            finish(self.db, trial["receipt"], "Unavailable view", "Unavailable", audit)
        with evaluation_db(self.db) as conn:
            self.assertIsNone(conn.execute("SELECT completed FROM employee_trials").fetchone()[0])

    def test_assistance_and_failures_are_logged(self):
        trial = start(self.db, "p", 2, "01", "pilot")
        with self.assertRaises(ValueError):
            finish(self.db, trial["receipt"], "Hold.", "Viewed")

        def unavailable(_):
            raise OSError("Model unavailable")

        result = assist(self.db, trial["receipt"], unavailable)
        self.assertEqual(result["status"], "failed")
        with self.assertRaises(ValueError):
            assist(self.db, trial["receipt"], unavailable)
        finish(self.db, trial["receipt"], "Refer to inspection.", "Viewed")

    def test_interrupted_assistance_cannot_permanently_lock_an_answer(self):
        import json

        trial = start(self.db, "participant", 2, "01", "pilot")
        with evaluation_db(self.db) as conn:
            conn.execute("UPDATE employee_trials SET assistance=? WHERE receipt=?",
                         (json.dumps({"status": "running", "started": 100}), trial["receipt"]))
        with patch("recovery.study.time.time", return_value=110), self.assertRaises(ValueError):
            finish(self.db, trial["receipt"], "Hold pending assessment.", "Viewed")
        with patch("recovery.study.time.time", return_value=341):
            finish(self.db, trial["receipt"], "Hold pending assessment.", "Viewed")
        with evaluation_db(self.db) as conn:
            recorded = json.loads(conn.execute("SELECT assistance FROM employee_trials").fetchone()[0])
        self.assertEqual(recorded["status"], "interrupted")
        self.assertIsNone(recorded["cost_usd"])

    def test_configured_model_price_keeps_unknown_values_and_cached_usage(self):
        import os
        from types import SimpleNamespace
        from recovery.case_evaluation import agent_answer, load_cards

        usage = SimpleNamespace(input_tokens=100, input_tokens_details=SimpleNamespace(cached_tokens=20),
                                output_tokens=10)
        response = SimpleNamespace(model="measured-model", usage=usage, output_text="Hold for inspection.")
        env = {"RECOVERY_PRICE_MODEL": response.model, "RECOVERY_USD_PER_M_INPUT": "2",
               "RECOVERY_USD_PER_M_CACHED": "1", "RECOVERY_USD_PER_M_OUTPUT": "3"}
        with patch("recovery.case_evaluation._client") as client, patch.dict(os.environ, env):
            client.return_value.responses.create.return_value = response
            for rate, expected in (("2", 0.00021), ("N/A", None), ("nan", None), ("-1", None)):
                with patch.dict(os.environ, RECOVERY_USD_PER_M_INPUT=rate):
                    metrics = {}
                    self.assertEqual(agent_answer(load_cards()["03"], metrics)[0], response.output_text)
                    self.assertEqual(metrics["cost_usd"], expected)
                    self.assertEqual(metrics["usage"]["cached_input_tokens"], 20)

    def test_all_pilot_intakes_and_three_operator_paths_through_ui(self):
        from streamlit.testing.v1 import AppTest
        from recovery.study import PILOT_IDS
        from evaluator.grade import prepare_grading, record_grade

        entry = self.db.with_suffix(".py")
        entry.write_text(
            "from pathlib import Path\nfrom recovery.study_ui import render\n"
            "render(Path(__file__).with_name('evaluation.db'))"
        )
        with patch(
            "recovery.study_ui.run_card",
            return_value={"status": "submitted", "answer": "Scripted test suggestion."},
        ):
            for case in PILOT_IDS:
                for cohort in range(3):
                    app = AppTest.from_file(str(entry)).run()
                    app.text_input[0].set_value(f"test-{cohort}")
                    app.selectbox[0].select(cohort)
                    app.selectbox[1].select(case).run()
                    app.button[0].click().run()
                    trial = app.session_state.employee_trial
                    self.assertEqual(trial["arm"], ARMS[(int(case) - 1 + cohort) % 3])
                    if trial["arm"] == ARMS[2]:
                        app.button[0].click().run()
                    app.text_area[0].set_value("Test placeholder with no decision.")
                    app.radio[0].set_value("Viewed").run()
                    app.button[-1].click().run()
                    self.assertFalse(list(app.exception))
                    saved, reference = prepare_grading(self.db, trial["receipt"])
                    self.assertEqual(reference["id"], case)
                    self.assertEqual(
                        saved["answer"], "Test placeholder with no decision."
                    )
                    record_grade(self.db, trial["receipt"], [0, 0, 0])
        self.assertEqual(len(results(self.db)), 15)

    def test_export_preserves_missing_costs_and_does_not_mix_phases(self):
        import csv
        import json
        from evaluator.study_report import export, import_run
        from uuid import uuid4

        receipt = str(uuid4())
        answer = self.db.with_suffix(".jsonl")
        marks = self.db.with_suffix(".marks")
        answer.write_text(
            json.dumps(
                dict(
                    id=receipt,
                    case_id="04",
                    arm="Agent alone",
                    phase="pilot",
                    status="submitted",
                    model="test",
                    answer="Get a photo.",
                    usage={
                        "input_tokens": 9,
                        "cached_input_tokens": 3,
                        "output_tokens": 4,
                    },
                    cost_usd=None,
                    elapsed_seconds=2.3,
                    photo_status="attached",
                )
            )
            + "\n"
        )
        marks.write_text(
            json.dumps(
                {
                    "marks": [
                        dict(
                            receipt=receipt,
                            points=[1, 0, 1],
                            correct_followup=True,
                            missed_hold=False,
                            unsupported_release=False,
                        )
                    ]
                }
            )
            + "\n"
        )
        import_run(self.db, answer, marks)
        import_run(self.db, answer, marks)
        dest = self.db.with_suffix(".csv")
        export(self.db, dest)
        with dest.open() as f:
            (row,) = list(csv.DictReader(f))
        self.assertEqual(
            (row["phase"], row["receipt"], row["score"]), ("pilot", receipt, "2")
        )
        self.assertEqual(
            (row["model_cost_usd"], row["elapsed_seconds"], row["correct_followup"]),
            ("", "2.3", "True"),
        )
