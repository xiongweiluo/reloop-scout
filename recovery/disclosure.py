"""Versioned buyer-facing statements for an As-Is sale."""
import hashlib
import json


def subjects(snapshot):
    items = {}
    for defect in snapshot["defects"]:
        ref = defect.get("evidence_ref", {})
        label = defect.get("photo_label", "")
        digest = ref.get("sha256") or snapshot.get("photos", {}).get(label, "")
        identity = [snapshot["case_id"], defect["type"], defect["location"], defect.get("note", ""), label, digest]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        text = f"{defect['type'].replace('_', ' ').capitalize()} at {defect['location']}."
        if label:
            text += f" See {label}."
        items[key] = dict(text=text, photo=label, sha256=digest, location=defect["location"], defect=defect["type"])
    for kind in ("missing", "damaged"):
        for part, qty in snapshot.get(kind + "_qty", {}).items():
            if qty > 0:
                items[f"{snapshot['case_id']}:{kind}:{part}:{qty}"] = dict(text=f"{qty} × {part} {kind}.", photo="", sha256="")
    return items


def disclosure_required(review):
    return review["route"]["id"] == "sell_without_repair" and bool(subjects(review["inspection"]))


def disclosure_ready(review):
    if not disclosure_required(review):
        return True
    record = review.get("buyer_disclosure") or {}
    if not isinstance(record, dict):
        return False
    lines = record.get("statements", {})
    return (isinstance(record.get("confirmed_by"), str) and bool(record["confirmed_by"].strip())
            and isinstance(lines, dict) and lines.keys() == subjects(review["inspection"]).keys()
            and all(isinstance(text, str) and text.strip() for text in lines.values()))
