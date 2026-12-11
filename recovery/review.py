"""Shared evaluation and the evidence a staff member reviews before approval."""

from __future__ import annotations

from recovery.handoff import has_seller, item_origin
from recovery.valuation import GRADES, evidence_key
from recovery.evidence import functional_findings, inspection_conclusions, release_gaps
from recovery.decisions import evaluate_recovery, route_by_id


class ReviewConflict(ValueError):
    """The desk must review the ticket again before continuing."""


def reopened_draft(ticket):
    """Return the reopening revision and whether staff saved a review in this cycle."""
    if not ticket or ticket["status"] != "draft":
        return None
    saved = False
    for event in reversed(ticket.get("history", [])):
        if event.get("reopened"):
            return event["revision"], saved
        if "outcome" in event:
            break
        if event.get("status") == "draft" and event.get("note") == "Draft saved":
            saved = True
    return None


STATUS_LABELS = {
    "draft": "Draft",
    "approved": "Handed off",
    "in_progress": "In progress",
    "inspection": "Inspection",
    "reassessment": "Awaiting route review",
    "closed": "Completed",
    "cancelled": "Cancelled",
}


def inspection_hold(order):
    return order["route_id"] == "hold_for_inspection" and order["status"] in ("approved", "inspection", "in_progress")


def can_edit_condition(order):
    return (not order or order["status"] in ("closed", "cancelled") or inspection_hold(order)
            or (order["status"] == "draft" and not last_inspection(order)))


def order_state(order):
    status = order["status"]
    if status == "reassessment":
        return "Inspection passed · choose a recovery action"
    if inspection_hold(order):
        outcome = (last_inspection(order) or {}).get("outcome", order.get("inspection_outcome"))
        return "Inspection failed · on hold" if outcome == "failed" else "Sent for inspection · awaiting result"
    if status == "draft":
        reopened = reopened_draft(order)
        if order.get("reopened") or (reopened and not reopened[1]):
            return "Reopened · revised draft needed"
        return f"Draft · not handed off yet · {order['route_title']}"
    if status == "in_progress" and order["route_id"] == "clean_and_repair":
        return "Repair in progress · Clean and repair"
    return f"{STATUS_LABELS[status]} · {order['route_title']}"


def last_inspection(ticket):
    if ticket:
        for event in reversed(ticket.get("history", [])):
            if event.get("reopened"):
                return None
            if "outcome" in event:
                return event
    return None


def physical_inspection(snapshot):
    return {k: v for k, v in snapshot.items() if k != "valuation"}


def valuation_matches(snapshot, valuation):
    if not valuation or valuation.get("grade") not in GRADES or not valuation.get("confirmed_by"):
        return False
    return valuation.get("findings") == evidence_key(snapshot["article_id"], snapshot["defects"],
        snapshot["functional_notes"], snapshot.get("photo_evidence"), snapshot.get("photos", {}),
        snapshot.get("missing_qty"), snapshot.get("damaged_qty"))


def handoff_blocker(case, snapshot, route):
    if route == "hold_for_inspection":
        return None
    if item_origin(case) is None and case and case.get("intake_id"):
        return "Confirm the original item source in Photos & condition."
    if (has_seller(case) or route == "sell_without_repair") and not valuation_matches(snapshot, snapshot.get("valuation")):
        return "Confirm the condition grade and any customer offer before hand-off."
    return None


def evaluate_snapshot(snapshot, catalog, reserved, inspection_result=None, *, active_repairs=0):
    cleared = ()
    if (inspection_result and inspection_result["outcome"] == "passed"
            and physical_inspection(inspection_result["evidence"]) == physical_inspection(snapshot)):
        cleared = tuple(inspection_result["cleared_safety_types"])
    article_id = snapshot["article_id"]
    gaps = release_gaps(catalog.product(article_id), snapshot.get("photo_evidence"))
    if snapshot.get("pending_inspection"):
        gaps.append({"request": "Complete the outstanding physical inspection from the cancelled order."})
    credit = snapshot.get("buyback_credit")
    if credit is None and item_origin(snapshot) == "internal_recovery":
        credit = 0.0
    return evaluate_recovery(
        product=catalog.product(article_id),
        parts=catalog.parts_for(article_id),
        stock=catalog.stock_by_id,
        assumptions=catalog.assumptions,
        defects=snapshot["defects"],
        missing_qty=snapshot["missing_qty"],
        damaged_qty=snapshot["damaged_qty"],
        functional_notes=" ".join(dict.fromkeys(filter(None, (snapshot["functional_notes"], *functional_findings(snapshot.get("photo_evidence")))))),
        sale_price_override=snapshot["sale_price"],
        buyback_credit=credit,
        reserved_qty=reserved,
        cleared_safety_types=cleared,
        evidence_checks=gaps,
        active_repairs=active_repairs,
        grade=(snapshot.get("valuation") or {}).get("grade"),
        buyback_offer=(snapshot.get("valuation") or {}).get("offer"),
    )


def ticket_review(snapshot, catalog, evaluation, route_id):
    if not snapshot["identity_confirmed"] or not snapshot["checklist_confirmed"]:
        raise ReviewConflict("Confirm the article and the parts checklist first.")
    route = route_by_id(evaluation, route_id)
    if route is None:
        raise ReviewConflict("Select a route on the options step.")
    if not route["eligible"]:
        raise ReviewConflict(route["reason"])
    return {
        "inspection": snapshot,
        "inspection_conclusions": inspection_conclusions(snapshot, catalog.product(snapshot["article_id"])),
        "route": route,
        "manual_id": catalog.product(snapshot["article_id"]).get("manual_id") or "",
        "currency": evaluation["currency"],
        "fittings_list": "listed" if catalog.parts_for(snapshot["article_id"]) else "unknown",
        "assumptions_note": evaluation["assumption_note"],
    }



def decision_comparison(evaluation):
    return {
        "currency": evaluation["currency"],
        "recommended_route_id": evaluation["recommended_route_id"],
        "recommendation_note": evaluation.get("recommendation_note", ""),
        "recommendation_basis": evaluation.get("recommendation_basis", "net"),
        "routes": [{key: route[key] for key in ("id", "title", "eligible", "reason", "revenue", "cost", "net")}
                   for route in evaluation["routes"]],
    }


def approved_decision(order):
    for event in reversed(order.get("history", [])):
        if event.get("reopened"):
            return None
        if "decision_basis" in event:
            return event["decision_basis"]
        if event.get("note") == "Staff approved":
            return None
    return None
