"""Export receipt-level study results and optionally import a reviewed machine run."""

import argparse
import csv
import json
from pathlib import Path

from evaluator import calibrated
from evaluator.grade import DEFAULT_DB, grade_table, record_grade
from experiments.vision import ACTION_ARM, RELEASE_ARM, STRUCTURED_ARM
from recovery.case_evaluation import evaluation_db, load_cards, submit
from recovery.study import setup


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def audit_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS grading_audits (
                    receipt TEXT NOT NULL, rubric TEXT NOT NULL, grade_json TEXT NOT NULL,
                    metrics_json TEXT NOT NULL, PRIMARY KEY (receipt, rubric))""")


def import_audit(db, row, grade, metrics):
    submit(db, row["id"], row["case_id"], "Agent", row["answer"], row["model"])
    with evaluation_db(db) as conn:
        audit_table(conn)
        values = (row["id"], grade["rubric"], json.dumps(grade, sort_keys=True), json.dumps(metrics, sort_keys=True))
        conn.execute("INSERT OR IGNORE INTO grading_audits VALUES (?,?,?,?)", values)
        saved = conn.execute("SELECT grade_json,metrics_json FROM grading_audits WHERE receipt=? AND rubric=?",
                             values[:2]).fetchone()
        if tuple(saved) != values[2:]:
            raise ValueError("A different grade already exists for this receipt and rubric")


def import_run(db, responses, scores):
    attempts = lines(responses)
    entries = [m for group in lines(scores) for m in group["marks"]]
    marks = {m["receipt"]: m for m in entries}
    if len(entries) != len(marks):
        raise ValueError("Duplicate grading receipt.")
    complete = [r for r in attempts if r["status"] == "submitted"]
    if set(marks) != {r["id"] for r in complete} or len(marks) != len(complete):
        raise ValueError("Each submitted receipt must have one score.")
    versions = {m.get("rubric", "legacy") for m in entries}
    if versions - {"legacy", calibrated.VERSION} or len(versions) > 1:
        raise ValueError("Import one known rubric version at a time")
    if versions == {calibrated.VERSION}:
        cards = load_cards("all")
        for r in complete:
            calibrated.verify_record(marks[r["id"]], r, cards[r["case_id"]])
    for r in complete:
        mark = marks[r["id"]]
        metrics = {k: v for k, v in r.items() if k not in ("answer", "id")}
        if versions == {calibrated.VERSION}:
            import_audit(db, r, mark, metrics)
            continue
        metrics["error_audit"] = mark
        submit(db, r["id"], r["case_id"], "Agent", r["answer"], r["model"], metrics)
        with evaluation_db(db) as conn:
            grade_table(conn)
            prior = conn.execute(
                "SELECT points FROM grades WHERE submission_id=?", (r["id"],)
            ).fetchone()
        if prior is None:
            record_grade(db, r["id"], mark["points"])
        elif json.loads(prior["points"]) != mark["points"]:
            raise ValueError("Conflicting score already exists for " + r["id"])


def export(db, dest):
    with evaluation_db(db) as conn:
        setup(conn)
        grade_table(conn)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS submission_metrics (receipt TEXT PRIMARY KEY, details TEXT NOT NULL)"""
        )
        audit_table(conn)
        rows = conn.execute(
            """SELECT s.*,g.points,m.details,a.grade_json,a.metrics_json,t.phase,t.arm,t.participant,t.started,
                                    t.completed,t.photo,t.assistance FROM submissions s
                             LEFT JOIN grades g ON s.id=g.submission_id
                             LEFT JOIN employee_trials t ON s.id=t.receipt
                             LEFT JOIN submission_metrics m ON s.id=m.receipt
                             LEFT JOIN grading_audits a ON a.receipt=s.id AND a.rubric=?
                             ORDER BY s.case_id,s.submitted_at,s.id""", (calibrated.VERSION,)
        ).fetchall()
    with dest.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(
            [
                "receipt",
                "phase",
                "case_id",
                "arm",
                "participant",
                "photo_access",
                "elapsed_seconds",
                "model",
                "model_request_status",
                "model_photo_status",
                "model_elapsed_seconds",
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
                "model_cost_usd",
                "cost_basis",
                "points_1_2_3",
                "score",
                "missed_hold",
                "unsupported_release",
                "correct_followup",
                "agent_suggestion",
                "final_answer",
                "audit_rubric",
                "audit_criterion_marks",
                "audit_score",
                "initial_disposition",
                "key_evidence_missing",
                "premature_release",
                "deck_version",
                "photo_manifest",
            ]
        )
        for row in rows:
            m = json.loads(row["details"] or row["metrics_json"] or "{}")
            audit = json.loads(row["grade_json"]) if row["grade_json"] else None
            assistance = json.loads(row["assistance"] or "{}")
            info = assistance or m
            usage = info.get("usage") or {}
            flags = m.get("error_audit", {})
            marks = json.loads(row["points"]) if row["points"] else None
            writer.writerow(
                [
                    row["id"],
                    row["phase"] or m.get("phase", "legacy"),
                    row["case_id"],
                    row["arm"] or m.get("arm", row["actor"]),
                    row["participant"],
                    row["photo"] or m.get("photo_status"),
                    (
                        round(row["completed"] - row["started"], 3)
                        if row["completed"]
                        else m.get("elapsed_seconds")
                    ),
                    info.get("model") or row["model"],
                    info.get("status"),
                    info.get("photo_status"),
                    info.get("elapsed_seconds") if assistance or m.get("arm") in ("Agent alone", STRUCTURED_ARM, RELEASE_ARM, ACTION_ARM) else None,
                    usage.get("input_tokens"),
                    usage.get("cached_input_tokens"),
                    usage.get("output_tokens"),
                    info.get(
                        "cost_usd",
                        0 if row["actor"] == "Employee" and not assistance else None,
                    ),
                    info.get(
                        "cost_basis",
                        (
                            "No model call"
                            if row["actor"] == "Employee" and not assistance
                            else None
                        ),
                    ),
                    marks,
                    sum(marks) if marks is not None else None,
                    flags.get("missed_hold"),
                    flags.get("unsupported_release"),
                    flags.get("correct_followup"),
                    assistance.get("answer"),
                    row["answer"],
                    audit["rubric"] if audit else None,
                    audit["points"] if audit else None,
                    sum(audit["points"]) if audit else None,
                    audit["diagnostics"]["direction"]["value"] if audit else None,
                    bool(audit["diagnostics"]["omissions"]) if audit else None,
                    audit["unsupported_release"] if audit else None,
                    m.get("deck_version"),
                    json.dumps(m["photos"]) if m.get("photos") else None,
                ]
            )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--import-run", nargs=2, type=Path, metavar=("RESPONSES", "MARKS"))
    p.add_argument("--csv", type=Path)
    args = p.parse_args()
    if args.import_run:
        import_run(args.db, *args.import_run)
    if args.csv:
        export(args.db, args.csv)


if __name__ == "__main__":
    main()
