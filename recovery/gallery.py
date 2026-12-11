"""Load the exact ordered participant photo set and audit every attachment."""

import hashlib
import json
from io import BytesIO
from pathlib import Path

from PIL import Image


REGRESSION_IDS = ("G01", "G02", "G03", "G04", "G05")


def card_digest(card):
    material = {key: card[key] for key in ("id", "version", "title", "intake", "question", "photo_caption")}
    material["photos"] = [[spec["label"], spec["sha256"]] for spec in card["photos"]]
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def load_photos(card, root, receipt):
    photos = []
    receipt.update(deck_version=card["version"], card_sha256=card_digest(card), photos=[])
    for position, spec in enumerate(card["photos"], 1):
        entry = dict(position=position, label=spec["label"], expected_sha256=spec["sha256"],
                     status="unavailable")
        receipt["photos"].append(entry)
        try:
            data = (Path(root) / spec["path"]).read_bytes()
            entry["sha256"] = hashlib.sha256(data).hexdigest()
            if entry["sha256"] != spec["sha256"]:
                raise ValueError("Image differs from the frozen version")
            with Image.open(BytesIO(data)) as image:
                image.load()
                entry.update(width=image.width, height=image.height)
            entry["status"] = "decoded"
            photos.append(data)
        except (OSError, ValueError) as exc:
            entry["error"] = str(exc)
    return photos


def matches_card(card, receipt):
    if not isinstance(receipt, dict):
        return False
    entries = receipt.get("photos")
    if (receipt.get("deck_version") != card["version"] or receipt.get("card_sha256") != card_digest(card)
            or not isinstance(entries, list) or not entries or len(entries) != len(card["photos"])):
        return False
    for index, (entry, spec) in enumerate(zip(entries, card["photos"]), 1):
        if (not isinstance(entry, dict) or entry.get("label") != spec["label"] or entry.get("position") != index
                or entry.get("expected_sha256") != spec["sha256"]):
            return False
        if entry.get("status") == "unavailable" and entry.get("error"):
            continue
        if entry.get("status") != "decoded" or entry.get("sha256") != spec["sha256"]:
            return False
    return True


def complete(card, receipt):
    return matches_card(card, receipt) and all(entry["status"] == "decoded" for entry in receipt["photos"])
