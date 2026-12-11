"""Evaluator-only scoring for submitted case-card responses. Run with python -m evaluator.grade."""

import argparse
import json
from pathlib import Path

from recovery.case_evaluation import evaluation_db


REFERENCE_DIR = Path(__file__).resolve().parent / "references"
DEFAULT_DB = REFERENCE_DIR.parents[1] / "var" / "evaluation.db"


def reference_dir(case_id):
    return REFERENCE_DIR.parent / "gallery" if case_id.startswith("G") else REFERENCE_DIR


def sample_rubric(case_id):
    """Use a generic rubric for the synthetic teaching cases only."""
    from recovery.case_evaluation import load_cards
    card = load_cards("all")[case_id]
    return dict(id=case_id, title=card["title"], route="Assess the proposed action against the supplied facts.",
                source_notes=["Synthetic teaching example"], follow_up_links=[], criteria=[
                    "Distinguishes visible details from reported or unknown conditions.",
                    "Names the relevant physical check or missing evidence for this case.",
                    "Ties a feasible next action to the result of that check.",
                ])


def prepare_grading(db, receipt):
    with evaluation_db(db) as conn:
        row = conn.execute("SELECT * FROM submissions WHERE id=?", (receipt,)).fetchone()
    if row is None:
        raise ValueError("No submitted answer has this receipt.")
    # The case ID comes exclusively from the committed submission.
    reference = sample_rubric(row["case_id"])
    return dict(row), reference


def grade_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS grades (
        submission_id TEXT PRIMARY KEY REFERENCES submissions(id), points TEXT NOT NULL,
        graded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")


def record_grade(db, receipt, points):
    if len(points) != 3 or any(type(p) is not int or p not in (0, 1) for p in points):
        raise ValueError("Enter exactly three marks of 0 or 1.")
    with evaluation_db(db) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        grade_table(conn)
        if not conn.execute("SELECT 1 FROM submissions WHERE id=?", (receipt,)).fetchone():
            raise ValueError("No submitted answer has this receipt.")
        prior = conn.execute("""INSERT INTO grades (submission_id, points) VALUES (?, ?)
                                ON CONFLICT(submission_id) DO NOTHING""", (receipt, json.dumps(points)))
        if not prior.rowcount:
            raise ValueError("This submission has already been graded.")


def results(db):
    with evaluation_db(db) as conn:
        grade_table(conn)
        return conn.execute("""SELECT s.id, s.case_id, s.actor, s.model, g.points FROM submissions s
                               LEFT JOIN grades g ON g.submission_id=s.id ORDER BY s.submitted_at, s.id""").fetchall()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("receipt", nargs="?", help="Submission to score. Omit to list submitted work and scores.")
    args = parser.parse_args()
    if not args.receipt:
        print("Receipt | Case | Respondent | Model | Score")
        for row in results(args.db):
            score = f"{sum(json.loads(row['points']))}/3" if row["points"] else "pending"
            print(f"{row['id']} | {row['case_id']} | {row['actor']} | {row['model']} | {score}")
        return
    try:
        row, ref = prepare_grading(args.db, args.receipt)
        print(f"Case {ref['id']} · {ref['title']}\n\nSubmitted answer\n{row['answer']}\n\nReference decision\n{ref['route']}")
        print("\n".join(ref["source_notes"] + ref["follow_up_links"]))
        points = []
        for n, criterion in enumerate(ref["criteria"], 1):
            print(f"\n{n}. {criterion}")
            while (mark := input("Award 0 or 1 point: ").strip()) not in ("0", "1"):
                print("Enter 0 or 1.")
            points.append(int(mark))
        record_grade(args.db, args.receipt, points)
        print(f"Score saved: {sum(points)}/3.")
    except (ValueError, EOFError) as exc:
        parser.exit(1, f"Grade not saved. {exc}\n")


if __name__ == "__main__":
    main()
