"""Fixed records for photo assessment and tickets.

The vision model fills a defect report only. Prices, routes, and ticket
status are written by the desk after the employee confirms them.
"""

from __future__ import annotations


DEFECT_TYPES = (
    "stain",
    "scratch",
    "chip",
    "crack",
    "discoloration",
    "dirt",
    "missing_visible_part",
    "safety",
    "mould",
    "structural_failure",
    "other",
)

STAFF_DEFECT_GROUPS = {
    "Surface": ("stain", "scratch", "chip", "discoloration", "dirt", "dent", "peeling_finish"),
    "Odour & moisture": ("odour", "dampness", "mould"),
    "Operation": ("jammed_drawer", "sticking_door", "damaged_runner", "loose_hinge", "other_operating_fault"),
    "Structure & fittings": ("crack", "loose_joint", "missing_visible_part", "structural_failure", "safety"),
    "Other": ("other",),
}
STAFF_DEFECT_LABELS = {kind: f"{group} · {kind.replace('_', ' ').capitalize()}"
                      for group, kinds in STAFF_DEFECT_GROUPS.items() for kind in kinds}

DEFECT_SOURCES = ("vision", "staff_report")

TICKET_STATUSES = ("draft", "approved", "in_progress", "inspection", "reassessment", "closed", "cancelled")


def finding_groups(defects, owners=()):
    """Group source views, retaining independent staff entries and repeated marks within one view."""
    groups, occurrences = {}, {}
    for index, defect in enumerate(defects):
        owner = owners[index] if index < len(owners) else ""
        if group := defect.get("observation_group"):
            key = ("reviewed", owner, group)
        elif defect.get("source") == "staff_report" or not defect.get("photo_label"):
            key = ("individual", index)
        else:
            description = tuple(str(defect.get(k, "")).strip().casefold() for k in ("type", "location", "note"))
            view = (owner, description, defect["photo_label"])
            count = occurrences.get(view, 0)
            key = ("legacy_photo", owner, description, count)
            occurrences[view] = count + 1
        groups.setdefault(key, []).append(index)
    return list(groups.values())


def model_defect_schema() -> dict:
    """JSON schema sent to the model. Source is added after the call."""
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "summary": {"type": "string"},
            "follow_up_photos": {"type": "array", "items": {"type": "string"}},
            "defects": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "type": {"type": "string", "enum": list(DEFECT_TYPES)},
                        "location": {"type": "string"},
                        "confidence": {"type": "number"},
                        "photo_label": {"type": "string"},
                        "note": {"type": "string"},
                    },
                    "required": ["type", "location", "confidence", "photo_label", "note"],
                },
            },
        },
        "required": ["summary", "follow_up_photos", "defects"],
    }


def defect_record(
    *,
    defect_type: str,
    location: str,
    source: str = "staff_report",
    confidence: float | None = None,
    photo_label: str = "",
    note: str = "",
) -> dict:
    allowed = DEFECT_TYPES if source == "vision" else STAFF_DEFECT_LABELS
    kind = defect_type if defect_type in allowed else "other"
    origin = source if source in DEFECT_SOURCES else "staff_report"
    score = None
    if confidence is not None:
        score = max(0.0, min(1.0, float(confidence)))
    return {
        "type": kind,
        "location": (location or "unspecified").strip() or "unspecified",
        "confidence": score,
        "photo_label": (photo_label or "").strip(),
        "note": (note or "").strip(),
        "source": origin,
    }


def normalize_defect(raw: dict, source: str | None = None) -> dict:
    confidence = raw.get("confidence")
    if confidence is None or confidence == "":
        parsed = None
    else:
        parsed = float(confidence)
    normalized = defect_record(
        defect_type=str(raw.get("type") or "other"),
        location=str(raw.get("location") or ""),
        source=source or str(raw.get("source") or "staff_report"),
        confidence=parsed,
        photo_label=str(raw.get("photo_label") or ""),
        note=str(raw.get("note") or ""),
    )
    if isinstance(raw.get("evidence_ref"), dict):
        normalized["evidence_ref"] = dict(raw["evidence_ref"])
    if normalized["source"] == "staff_report" and raw.get("supporting_photos"):
        normalized["supporting_photos"] = dict(raw["supporting_photos"])
    for field in ("observation_method", "observation_group"):
        if isinstance(raw.get(field), str) and raw[field]:
            normalized[field] = raw[field]
    return normalized


def ticket_document(
    *,
    ticket_id: str,
    case_id: str,
    article_id: str,
    manual_id: str,
    status: str,
    route_id: str,
    route_title: str,
    defects: list[dict],
    parts: list[dict],
    actions: list[str],
    labour_minutes: float | None,
    revenue: float | None,
    cost: float | None,
    net: float | None,
    currency: str,
    assumptions_note: str,
    assignee: str,
) -> dict:
    """The ticket the desk stores. The model does not author this object."""
    if status not in TICKET_STATUSES:
        raise ValueError(status)
    return {
        "ticket_id": ticket_id,
        "case_id": case_id,
        "article_id": article_id,
        "manual_id": manual_id,
        "status": status,
        "route_id": route_id,
        "route_title": route_title,
        "defects": [normalize_defect(item) for item in defects],
        "parts": [
            {
                "part_id": str(part.get("part_id") or ""),
                "name": str(part.get("name") or ""),
                "qty": int(part.get("qty") or 0),
            }
            for part in parts
            if int(part.get("qty") or 0) > 0
        ],
        "actions": [str(action) for action in actions],
        "estimate": {
            "currency": currency,
            "labour_minutes": labour_minutes,
            "revenue": revenue,
            "cost": cost,
            "net": net,
            "assumptions_note": assumptions_note,
        },
        "assignee": assignee,
    }


def ticket_document_from_row(row: dict) -> dict:
    document = ticket_document(
        ticket_id=row["ticket_id"],
        case_id=row["case_id"],
        article_id=row["article_id"],
        manual_id=row["manual_id"],
        status=row["status"],
        route_id=row["route_id"],
        route_title=row["route_title"],
        defects=row.get("defects") or [],
        parts=row.get("parts") or [],
        actions=row.get("actions") or [],
        labour_minutes=row.get("labour_minutes"),
        revenue=row.get("estimated_revenue"),
        cost=row.get("estimated_cost"),
        net=row.get("net_recovery"),
        currency=row.get("currency") or "CHF",
        assumptions_note=row.get("assumptions_note") or "",
        assignee=row.get("assignee") or "",
    )
    review = row.get("review") or {}
    if inspection := review.get("inspection"):
        from recovery.evidence import inspection_conclusions
        document["inspection_conclusions"] = review.get("inspection_conclusions") or inspection_conclusions(inspection)
    if row.get("department"):
        document["handoff"] = {k: row.get(k) for k in ("department", "received_by", "received_at")}
    disclosure = (row.get("review") or {}).get("buyer_disclosure")
    if disclosure:
        from recovery.disclosure import subjects
        document["buyer_disclosure"] = {**disclosure, "sources": subjects(row["review"]["inspection"])}
    return document
