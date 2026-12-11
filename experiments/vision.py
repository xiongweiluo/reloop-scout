"""Run isolated, image-attached inference for one pilot or formal card at a time."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from io import BytesIO
from uuid import uuid4

from PIL import Image
from recovery.gallery import REGRESSION_IDS, complete, load_photos
from recovery.case_evaluation import CARD_DIR, load_cards

PILOT = ("01", "02", "04", "06", "09")
from recovery.codex import MODEL, infer
INSTRUCTIONS = (
    "Respond in English as a furniture recovery employee using only the attached image and "
    "the participant card below. Answer the desk question with evidence, uncertainty, "
    "and the next disposition or checks. Do not use tools, external information, or files. "
    "Begin with one concrete visible detail. If the image is unavailable, say so."
)


STRUCTURED_ARM = "Agent alone / structured evidence"
RELEASE_ARM = "Agent alone / structured release conditions"
ACTION_ARM = "Agent alone / staged decision evidence"
CARD_FIELDS = ("title", "intake", "photo_caption", "question")


def card_prompt(card, structured=False, *, release=False, actionable=False):
    labels = [p["label"] for p in card.get("photos", [])] or ["Intake"]
    instructions = INSTRUCTIONS if "photos" not in card else INSTRUCTIONS.replace("attached image", "ordered attached images") + " Image order: " + ", ".join(labels) + "."
    if structured:
        from recovery.llm import photo_evidence_instructions, photo_report_format
        instructions += ("\n" + photo_evidence_instructions(release=release, actionable=actionable)
                         + " Answer the desk question in the decision fields of the relevant checks. "
                           "Use an empty existing_check_id for each new check."
                         + photo_report_format(labels, release=release, historical="photos" not in card))
    return instructions + "\n\n" + "\n\n".join(card[k] for k in CARD_FIELDS)


def run_card(card, phase, *, paired_with=None, release=False, actionable=False, photo_root=CARD_DIR):
    if card["id"] in REGRESSION_IDS and phase in ("formal", "pilot", "holdout"):
        raise ValueError("This gallery case is reserved for regression.")
    if actionable and not release:
        raise ValueError("Decision evidence needs the release-condition format")
    if release and paired_with is None and phase != "holdout":
        raise ValueError("A release-condition trial requires a structured baseline receipt")
    started = time.monotonic()
    arm = "Agent alone"
    if release:
        arm = ACTION_ARM if actionable else RELEASE_ARM
    elif paired_with is not None:
        arm = STRUCTURED_ARM
    result = dict(
        id=str(uuid4()),
        case_id=card["id"],
        phase=phase,
        arm=arm,
        model=MODEL,
        backend="Codex CLI / ChatGPT",
        cost_usd=None,
        cost_basis="Subscription; per-call charge unavailable",
        started_at=datetime.now(timezone.utc).isoformat(),
        photo_status="unverified",
    )
    try:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            if "photos" in card:
                images = load_photos(card, photo_root, result)
                if not complete(card, result):
                    raise ValueError("Incomplete or changed participant photo set.")
                photo = []
                for index, raw in enumerate(images, 1):
                    target = directory / f"photo-{index:02}.jpg"
                    target.write_bytes(raw)
                    photo.append(target)
                digests = [p["sha256"] for p in result["photos"]]
                result.update(photo_status="decoded", photo_sha256=hashlib.sha256(json.dumps(digests).encode()).hexdigest())
            else:
                data = (photo_root / card["photo"]).read_bytes()
                with Image.open(BytesIO(data)) as img:
                    img.verify()
                photo = directory / "photo.jpg"
                photo.write_bytes(data)
                result.update(
                    photo_status="decoded", photo_sha256=hashlib.sha256(data).hexdigest()
                )
            structured = release or paired_with is not None
            prompt = card_prompt(card, structured, release=release, actionable=actionable)
            if structured or "photos" in card:
                result["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
            if paired_with is not None:
                if "photos" in card and (paired_with.get("case_id") != card["id"] or not complete(card, paired_with)):
                    raise ValueError("The paired receipt belongs to a different gallery card or photo version.")
                result["baseline_receipt"] = paired_with["id"]
                if result["photo_sha256"] != paired_with["photo_sha256"]:
                    raise ValueError("Photo bytes differ from the frozen baseline.")
            answer, usage = infer(prompt, photo, directory)
            if structured:
                from recovery.llm import _read_report
                result.update(answer=answer, usage=usage, photo_status="attached")
                _read_report(answer, card.get("photos", [{"label": "Intake"}]), release=release, linked=release and "photos" in card)
            result.update(
                answer=answer, usage=usage, status="submitted", photo_status="attached"
            )
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        result.update(status="failed", error=str(exc)[-1000:])
    result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument("phase", choices=["pilot", "formal", "regression"])
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--cases", nargs="+")
    p.add_argument("--verify-photos", action="store_true", help="Audit gallery bytes without running a model.")
    p.add_argument("--baseline", type=Path, help="Frozen free-answer gallery receipts for paired structured release assessment.")
    p.add_argument("--deck", choices=["original", "gallery"], default="original")
    args = p.parse_args()
    if args.deck == "gallery" and args.phase != "regression" and not args.verify_photos:
        p.error("Use the regression phase for the frozen gallery.")
    if args.phase == "regression" and args.deck != "gallery":
        p.error("Use the gallery deck for the regression phase.")
    if (args.verify_photos or args.baseline) and args.deck != "gallery":
        p.error("Use the gallery deck for these options.")
    if args.verify_photos and args.baseline:
        p.error("Choose photo verification or a paired run.")
    baselines = {}
    if args.baseline:
        for line in args.baseline.read_text().splitlines():
            row = json.loads(line)
            if row["status"] == "submitted":
                if row["arm"] != "Agent alone" or row["phase"] != args.phase or row["model"] != MODEL or row["case_id"] in baselines:
                    p.error("Expected one free-answer receipt per case from the same model and phase.")
                baselines[row["case_id"]] = row
    cards = load_cards(args.deck)
    ids = args.cases or (PILOT if args.phase == "pilot" and args.deck == "original" else list(cards))
    unknown = set(ids) - cards.keys()
    if unknown:
        p.error("Unknown case IDs: " + ", ".join(sorted(unknown)))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    existing = (
        [json.loads(line) for line in args.output.read_text().splitlines()]
        if args.output.exists()
        else []
    )
    if args.verify_photos:
        if args.output.exists():
            p.error("Choose a new output path for the photo audit.")
        with args.output.open("x") as output:
            passed = True
            for key in ids:
                audit = {"case_id": key, "type": "photo_verification"}
                load_photos(cards[key], CARD_DIR, audit)
                audit["status"] = "complete" if complete(cards[key], audit) else "failed"
                passed &= audit["status"] == "complete"
                output.write(json.dumps(audit) + "\n")
                print(key, audit["status"], len(audit["photos"]))
        if not passed:
            raise SystemExit("One or more photo sets are incomplete.")
        return
    if args.baseline and any(k not in baselines or not complete(cards[k], baselines[k]) for k in ids):
        p.error("A matching complete baseline attachment receipt is required for each selected card.")
    arm = RELEASE_ARM if args.baseline else "Agent alone"
    if any(r.get("arm") != arm or r.get("phase") != args.phase or r.get("case_id") not in cards for r in existing):
        p.error("Use a separate output path for each deck, arm and phase.")
    for row in existing:
        card = cards[row["case_id"]]
        if row.get("status") == "submitted" and "photos" in card:
            expected_prompt = card_prompt(card, bool(args.baseline), release=bool(args.baseline))
            if (not complete(card, row) or row.get("model") != MODEL
                    or row.get("prompt_sha256") != hashlib.sha256(expected_prompt.encode()).hexdigest()
                    or (args.baseline and row.get("baseline_receipt") != baselines.get(card["id"], {}).get("id"))):
                p.error("The output contains a different gallery version or baseline receipt.")
    done = {
        r["case_id"]
        for r in existing
        if r["status"] == "submitted" and r["phase"] == args.phase
    }
    failures = 0
    for case_id in dict.fromkeys(ids):
        if case_id in done:
            continue
        row = run_card(cards[case_id], args.phase, paired_with=baselines.get(case_id), release=bool(args.baseline))
        with args.output.open("a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(case_id, row["status"], row["elapsed_seconds"], flush=True)
        if row["status"] == "failed":
            failures += 1
            print(row["error"], flush=True)
            if row["photo_status"] != "unverified":
                break
    if failures:
        raise SystemExit("The run contains failed attempts. See the output receipts.")


if __name__ == "__main__":
    main()
