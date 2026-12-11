"""Condition grade, buyback offer and resale prices.

One condition grade drives two prices:
- the buyback offer paid to the customer once, at intake;
- the resale price used to compare recovery actions.

The grade suggestion is a fixed rule applied to the recorded findings, so the
same findings always give the same grade. Staff confirm or change it.
"""

from __future__ import annotations

import hashlib
import json

from recovery.schemas import finding_groups, normalize_defect


def fitting_issues(missing, damaged):
    """Represent only discrepancies. An all-zero count is equivalent to no issues."""
    return {key: [missing.get(key, 0), damaged.get(key, 0)] for key in sorted(missing.keys() | damaged.keys())
            if missing.get(key) or damaged.get(key)}


def counted_issues(rows):
    return fitting_issues({r["Number"]: r["Missing"] for r in rows},
                          {r["Number"]: r["Damaged"] for r in rows})


def evidence_key(article, defects, notes, packet, photos, missing=None, damaged=None):
    observations = sorted(json.dumps(normalize_defect(d), sort_keys=True) for d in defects)
    basis = [article, observations, (notes or "").strip(), (packet or {}).get("revision", 0), photos]
    if issues := fitting_issues(missing or {}, damaged or {}):
        basis.append(issues)
    return hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()


GRADES = ("as_new", "very_good", "well_used", "not_resellable")
DEFAULT_GRADES = {
    "as_new": {"label": "As new", "buyback_rate": 0.45, "resale_rate": 0.60},
    "very_good": {"label": "Very good", "buyback_rate": 0.35, "resale_rate": 0.50},
    "well_used": {"label": "Well-used", "buyback_rate": 0.25, "resale_rate": 0.40},
    "not_resellable": {"label": "Not resellable", "buyback_rate": 0.0, "resale_rate": None},
}
GRADE_RULES = {
    "as_new": "No visible defects at a normal viewing distance.",
    "very_good": "Up to two small cosmetic marks away from the main face, or marks that cleaning removes.",
    "well_used": "A mark on the main face, three or more marks, or clear wear. Still works as intended.",
    "not_resellable": "A crack, a safety concern or a functional problem.",
}
MAIN_FACE_WORDS = ("front", "top", "door", "face", "lid", "surface")
FACE_CATEGORIES = ("door_front",)
UNSURE_CONFIDENCE = 0.7


def grades(assumptions: dict) -> dict:
    configured = assumptions.get("condition_grades") or {}
    return {key: {**DEFAULT_GRADES[key], **(configured.get(key) or {})} for key in GRADES}


def grade_label(assumptions: dict, grade: str | None) -> str:
    return grades(assumptions)[grade]["label"] if grade in GRADES else "Not graded"


def chf(value: float) -> float:
    return round(float(value) + 1e-9, 2)


def suggest_grade(defects, functional_notes, product, assumptions, *, after_repair=False):
    """Return (grade, reasons, unsure) from the recorded findings."""
    lowered = lambda value: str(value or "").lower()
    blocking = {lowered(t) for t in assumptions.get("safety_defect_types") or []}
    blocking |= {lowered(t) for t in assumptions.get("defects_blocking_direct_sale") or ["crack"]}
    blocking |= {"crack", "safety", "structural_failure"}
    cleanable = {lowered(t) for t in assumptions.get("clean_defect_types") or []}
    unsure = any(d.get("confidence") is not None and float(d["confidence"]) < UNSURE_CONFIDENCE
                 for d in defects if d.get("source") == "vision")
    serious = sorted({lowered(d.get("type")) for d in defects if lowered(d.get("type")) in blocking})
    if serious:
        return "not_resellable", [f"Recorded {', '.join(serious)}."], unsure
    if (functional_notes or "").strip() and not after_repair:
        # A repair can address a functional problem, so it only closes resale as-is.
        return "not_resellable", ["Staff recorded a functional problem."], unsure
    marks = []
    for defect in defects:
        kind = lowered(defect.get("type"))
        if after_repair and (kind in cleanable or kind == "missing_visible_part"):
            continue
        marks.append(defect)
    if not marks:
        reason = "Nothing left after cleaning and refitting." if after_repair and defects else "No defects recorded."
        return "as_new", [reason], unsure
    face_item = product.get("category") in FACE_CATEGORIES
    on_face = [d for d in marks if lowered(d.get("type")) not in cleanable and
               (face_item or any(word in lowered(d.get("location")) for word in MAIN_FACE_WORDS))]
    if on_face:
        where = "the front of this item" if face_item else lowered(on_face[0].get("location"))
        return "well_used", [f"{lowered(on_face[0].get('type')).capitalize()} on {where}, which is the main face."], unsure
    # Staff-reviewed groups retain all source rows. Ungrouped staff entries are independent marks.
    mark_count = len(finding_groups(marks))
    if mark_count >= 3:
        return "well_used", [f"{mark_count} marks recorded."], unsure
    return "very_good", [f"{mark_count} small mark{'s' if mark_count != 1 else ''} away from the main face."], unsure


def buyback_offer(product, assumptions, grade):
    """Reference offer and allowed range for the customer payment."""
    retail = product.get("retail_price")
    if retail is None or grade not in GRADES:
        return None
    rate = float(grades(assumptions)[grade]["buyback_rate"] or 0)
    reference = chf(float(retail) * rate)
    band = float(assumptions.get("price_band") or 0.10)
    return {"reference": reference, "low": chf(reference * (1 - band)), "high": chf(reference * (1 + band)),
            "rate": rate, "retail": float(retail)}


def resale_price(product, assumptions, grade):
    retail = product.get("retail_price")
    rate = grades(assumptions)[grade]["resale_rate"] if grade in GRADES else None
    if retail is None or rate is None:
        return None
    return chf(float(retail) * float(rate))


def material_value(product, assumptions):
    rates = assumptions.get("material_value_per_kg") or {}
    lines = [(material, float(kg), float(rates.get(material) or 0))
             for material, kg in (product.get("materials_kg") or {}).items()]
    return chf(sum(kg * rate for _, kg, rate in lines)), lines
