"""Timed, counterbalanced employee trials. Only the participant-facing card is used."""

import json
import time
from uuid import uuid4

from recovery.gallery import REGRESSION_IDS, complete, matches_card
from recovery.llm import offline_mode
from recovery.case_evaluation import evaluation_db, load_cards


ARMS = ("Manual", "Checklist and calculator", "Employee plus Agent")
PILOT_IDS = ("01", "02", "04", "06", "09")


def setup(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS employee_trials (
        receipt TEXT PRIMARY KEY, participant TEXT NOT NULL, cohort INTEGER NOT NULL,
        case_id TEXT NOT NULL, phase TEXT NOT NULL, arm TEXT NOT NULL,
        started REAL NOT NULL, completed REAL, photo TEXT, assistance TEXT,
        UNIQUE(participant,case_id))"""
    )


def start(db, participant, cohort, case_id, phase):
    participant = participant.strip().casefold()
    if (
        not participant
        or cohort not in (0, 1, 2)
        or phase not in ("pilot", "formal", "regression")
        or case_id not in load_cards("all")
    ):
        raise ValueError("Select a participant code, cohort, phase and case.")
    if phase == "regression" and case_id not in REGRESSION_IDS:
        raise ValueError("Select a frozen gallery case for regression.")
    if phase == "pilot" and case_id not in PILOT_IDS and not case_id.startswith("G"):
        raise ValueError("This case is outside the pilot.")
    arm = ARMS[(int(case_id.removeprefix("G")) - 1 + cohort) % 3]
    with evaluation_db(db) as conn:
        setup(conn)
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT cohort FROM employee_trials WHERE participant=? LIMIT 1",
            (participant,),
        ).fetchone()
        if previous and previous[0] != cohort:
            raise ValueError("Keep the original cohort for this participant.")
        row = conn.execute(
            "SELECT * FROM employee_trials WHERE participant=? AND case_id=?",
            (participant, case_id),
        ).fetchone()
        if row:
            if row["phase"] != phase or row["completed"] is not None:
                raise ValueError(
                    "This participant has already seen this case. Choose another case."
                )
            return dict(row)
        if case_id in REGRESSION_IDS and phase != "regression":
            raise ValueError("This gallery case is reserved for regression.")
        if arm == ARMS[2] and offline_mode():
            raise ValueError("This assignment requires Agent assistance. Start it in a model-enabled session.")
        receipt = str(uuid4())
        conn.execute(
            """INSERT INTO employee_trials
            (receipt,participant,cohort,case_id,phase,arm,started) VALUES(?,?,?,?,?,?,?)""",
            (receipt, participant, cohort, case_id, phase, arm, time.time()),
        )
        return dict(
            conn.execute(
                "SELECT * FROM employee_trials WHERE receipt=?", (receipt,)
            ).fetchone()
        )


def assist(db, receipt, provider):
    # Claim once before requesting a potentially billable response.
    claim = json.dumps({"status": "running", "started": time.time()})
    with evaluation_db(db) as conn:
        setup(conn)
        cur = conn.execute(
            """UPDATE employee_trials SET assistance=?
                       WHERE receipt=? AND completed IS NULL AND arm=? AND assistance IS NULL""",
            (claim, receipt, ARMS[2]),
        )
        if not cur.rowcount:
            raise ValueError(
                "Assistance was already requested or is unavailable for this arm."
            )
        case_id = conn.execute(
            "SELECT case_id FROM employee_trials WHERE receipt=?", (receipt,)
        ).fetchone()[0]
    try:
        result = provider(load_cards("all")[case_id])
    except Exception as exc:
        result = {"status": "failed", "error": str(exc)}
    with evaluation_db(db) as conn:
        conn.execute(
            "UPDATE employee_trials SET assistance=? WHERE receipt=? AND completed IS NULL AND assistance=?",
            (json.dumps(result), receipt, claim),
        )
    return result


def finish(db, receipt, answer, photo, audit=None):
    if not answer.strip() or photo not in ("Viewed", "Unavailable"):
        raise ValueError("Record photo access and enter your final decision.")
    with evaluation_db(db) as conn:
        setup(conn)
        conn.execute("BEGIN IMMEDIATE")
        trial = conn.execute(
            "SELECT * FROM employee_trials WHERE receipt=?", (receipt,)
        ).fetchone()
        if not trial or trial["completed"] is not None:
            raise ValueError("This trial is missing or already submitted.")
        if trial["case_id"].startswith("G"):
            card = load_cards("gallery")[trial["case_id"]]
            if not matches_card(card, audit) or (photo == "Viewed" and not complete(card, audit)):
                raise ValueError("Record the complete image set or mark photo access unavailable.")
            conn.execute("CREATE TABLE IF NOT EXISTS submission_metrics (receipt TEXT PRIMARY KEY, details TEXT NOT NULL)")
            conn.execute("INSERT INTO submission_metrics VALUES (?,?)", (receipt, json.dumps(audit)))
        if trial["arm"] == ARMS[2]:
            assistance = json.loads(trial["assistance"] or "{}")
            if not assistance and not (trial["case_id"].startswith("G") and photo == "Unavailable"):
                raise ValueError("Request the Agent assessment first.")
            if trial["case_id"].startswith("G") and assistance.get("status") == "submitted" and not complete(card, assistance):
                raise ValueError("The Agent and employee received different gallery materials. Review the trial before submission.")
            if assistance.get("status") == "running":
                # The image download and inference each have bounded timeouts.
                if time.time() - assistance.get("started", trial["started"]) < 240:
                    raise ValueError("The Agent assessment is still running.")
                interrupted = {"status": "interrupted", "cost_usd": None,
                               "cost_basis": "Interrupted request, usage unavailable"}
                conn.execute("UPDATE employee_trials SET assistance=? WHERE receipt=?",
                             (json.dumps(interrupted), receipt))
        conn.execute(
            """INSERT INTO submissions(id,case_id,actor,answer,model) VALUES(?,?,'Employee',?,'')""",
            (receipt, trial["case_id"], answer.strip()),
        )
        conn.execute(
            "UPDATE employee_trials SET completed=?, photo=? WHERE receipt=?",
            (time.time(), photo, receipt),
        )
