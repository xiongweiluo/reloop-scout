"""Deterministic eligibility and net-recovery calculation.

The model may explain these figures. It does not invent them.
"""

from __future__ import annotations

import re

from recovery.valuation import GRADES, buyback_offer as reference_offer, grades, material_value, resale_price, suggest_grade


# For old uncategorized staff observations. An explicitly reported operating issue
# can always be recorded in the dedicated field, in the employee's own words.
_OPERATION_FAULT = re.compile(
    r"\b(?:jammed|stuck|jams|sticks|binds|wobbles|seized)\b|"
    r"\b(?:can(?:not|'t)|won't|does(?:n't| not)|will not|unable to) "
    r"(?:fully )?(?:open|close|slide|lock|turn|extend|retract)\b|"
    r"\u5361\u4f4f|\u5361\u6b7b|\u62c9\u4e0d\u5f00|\u62bd\u4e0d\u51fa|\u5173\u4e0d\u4e0a|\u6253\u4e0d\u5f00", re.I)
_NEGATED_FAULT = re.compile(r"\b(?:no|not|never|no longer)(?: (?:getting|becoming|currently))?\s*$|(?:\u6ca1\u6709|\u5e76\u672a|\u672a|\u6ca1)$", re.I)


def describes_operating_fault(note):
    note = str(note or "").replace("’", "'")
    for match in _OPERATION_FAULT.finditer(note):
        if _NEGATED_FAULT.search(note[:match.start()]):
            continue
        # Adhesive labels can be stuck to a surface without impairing movement.
        if match.group().casefold() in ("stuck", "sticks", "binds"):
            if re.search(r"\s+(?:on|to)\s+(?:the\s+)?(?:surface|panel|front|side|top)\b", note[match.end():], re.I):
                continue
        return True
    return False


def chf(value: float) -> float:
    return round(float(value) + 1e-9, 2)


def evaluate_recovery(
    *,
    product: dict,
    parts: list[dict],
    stock: dict[str, dict],
    assumptions: dict,
    defects: list[dict],
    missing_qty: dict[str, int],
    damaged_qty: dict[str, int],
    functional_notes: str,
    sale_price_override: float | None = None,
    buyback_credit: float | None = None,
    reserved_qty: dict[str, int] | None = None,
    cleared_safety_types: tuple[str, ...] = (),
    evidence_checks=(),
    active_repairs: int = 0,
    grade: str | None = None,
    buyback_offer: float | None = None,
) -> dict:
    """Compare recovery actions on expected return = resale revenue - processing cost.

    The buyback paid to the customer is the same for every action, so it never
    changes the ranking. Each route also reports its result after the buyback.
    `sale_price_override` is accepted for older callers and no longer used.
    """
    reserved_qty = reserved_qty or {}
    currency = assumptions.get("currency") or product.get("currency") or "CHF"
    remaining_defects = [d for d in defects if str(d.get("type") or "").lower() not in cleared_safety_types]

    suggested, grade_reasons, unsure = suggest_grade(remaining_defects, functional_notes, product, assumptions)
    staff_grade = grade if grade in GRADES else None
    current_grade = staff_grade or suggested
    after, _, _ = suggest_grade(remaining_defects, functional_notes, product, assumptions, after_repair=True)
    rank = {key: index for index, key in enumerate(GRADES)}
    if buyback_offer is not None:
        paid, paid_source = chf(buyback_offer), "confirmed"
    elif buyback_credit is not None:
        paid, paid_source = chf(buyback_credit), "recorded"
    else:
        reference = reference_offer(product, assumptions, current_grade)
        paid, paid_source = (chf(reference["reference"]), "reference") if reference else (0.0, "none")
    repaired_grade = after if rank[after] < rank[suggested] and rank[after] < rank[current_grade] else current_grade

    defect_types = {str(item.get("type") or "").lower() for item in defects}
    safety_types = {item.lower() for item in assumptions.get("safety_defect_types") or []}
    clean_types = {item.lower() for item in assumptions.get("clean_defect_types") or []}
    blocking_defects = {item.lower() for item in assumptions.get("defects_blocking_direct_sale") or ["crack"]}
    safety_hold = bool((defect_types & safety_types).difference(cleared_safety_types))
    needs_clean = bool(defect_types & clean_types)
    functional = (functional_notes or "").strip()

    faults = sorted(defect_types & {"jammed_drawer", "sticking_door", "damaged_runner", "loose_hinge", "loose_joint", "other_operating_fault"})
    staff_faults = [d["note"].strip() for d in defects
                    if d.get("source") != "vision" and describes_operating_fault(d.get("note"))]
    functional = " · ".join(dict.fromkeys(filter(None, [functional, *staff_faults])))
    diagnose = bool(faults or functional)

    lines = []
    for part in parts:
        part_id = part["part_id"]
        expected = int(part.get("expected_qty") or 0)
        requested = int(missing_qty.get(part_id) or 0) + int(damaged_qty.get(part_id) or 0)
        replace = max(0, min(expected, requested))
        on_hand = int((stock.get(part_id) or {}).get("available_qty") or 0)
        available = max(0, on_hand - int(reserved_qty.get(part_id) or 0))
        unit_cost = chf((stock.get(part_id) or {}).get("unit_cost") or 0)
        lines.append(
            {
                "part_id": part_id,
                "name": part.get("name") or part_id,
                "role": part.get("role") or "",
                "expected_qty": expected,
                "missing_qty": int(missing_qty.get(part_id) or 0),
                "damaged_qty": int(damaged_qty.get(part_id) or 0),
                "intact_qty": max(0, expected - requested),
                "replace_qty": replace,
                "available_qty": available,
                "unit_cost": unit_cost,
                "line_cost": chf(unit_cost * replace),
                "blocks_sale_without_repair": bool(part.get("blocks_sale_without_repair")),
                "over_reported": requested > expected,
            }
        )

    counts_to_review = [line["part_id"] for line in lines if line["over_reported"]
                        or min(line["missing_qty"], line["damaged_qty"]) < 0]
    listed = {line["part_id"] for line in lines}
    for key in sorted((set(missing_qty) | set(damaged_qty)) - listed):
        if missing_qty.get(key) or damaged_qty.get(key):
            counts_to_review.append(key)
    blocking = [
        line
        for line in lines
        if line["blocks_sale_without_repair"] and (line["missing_qty"] > 0 or line["damaged_qty"] > 0)
    ]
    replacements = [line for line in lines if line["replace_qty"] > 0]
    short = [line for line in replacements if line["available_qty"] < line["replace_qty"]]

    rate = float(assumptions.get("labour_rate_per_hour") or 0)
    minutes = 0.0
    if needs_clean:
        minutes += float(assumptions.get("clean_minutes") or 0)
    replaced_units = sum(line["replace_qty"] for line in replacements)
    minutes += float(assumptions.get("minutes_per_replaced_unit") or 0) * replaced_units
    labour = chf(minutes / 60 * rate)
    parts_cost = chf(sum(line["line_cost"] for line in replacements))
    handling = chf(assumptions.get("repair_handling_cost") or 0)
    selling = chf(assumptions.get("selling_cost") or 0)
    repair_cost = chf(parts_cost + labour + handling + selling)
    capacity = max(0, int(assumptions.get("repair_capacity_free") or 0) - active_repairs)

    work_bits = []
    if needs_clean:
        work_bits.append("clean")
    if replaced_units:
        work_bits.append("refit")
    labour_label = "Labour"
    if work_bits:
        labour_label = "Labour, " + " and ".join(work_bits) + f", {minutes:g} min"
    labour_label += f" at {currency} {rate:.2f}/hour"

    repair_breakdown = []
    for line in replacements:
        repair_breakdown.append(
            {
                "label": f"{line['name']} {line['part_id']} × {line['replace_qty']}",
                "amount": line["line_cost"],
            }
        )
    if labour:
        repair_breakdown.append({"label": labour_label, "amount": labour})
    if handling:
        repair_breakdown.append({"label": "Handling", "amount": handling})
    if selling:
        repair_breakdown.append({"label": "Selling", "amount": selling})

    repair_actions = []
    if needs_clean:
        repair_actions.append("Clean the item.")
    for line in replacements:
        repair_actions.append(f"Replace {line['name']} {line['part_id']} × {line['replace_qty']}.")
    repair_actions.append("Inspect before any resale.")

    labels = grades(assumptions)
    retail = product.get("retail_price")

    def resale_basis(route_grade):
        price = resale_price(product, assumptions, route_grade)
        if price is None:
            return None, "No retail price on record."
        share = labels[route_grade]["resale_rate"]
        return price, (f"{labels[route_grade]['label']} resale price · {share:.0%} of the "
                       f"{currency} {float(retail):,.2f} retail price")

    routes: list[dict] = []

    diagnosis_hold = diagnose and (capacity <= 0 or bool(short))
    if safety_hold or evidence_checks or diagnosis_hold:
        inspection_actions = [
            f"Inspect the recorded crack at {defect.get('location') or 'the reported location'}."
            for defect in defects if str(defect.get("type")).lower() == "crack"
        ]
        routes.append(
            _route(
                route_id="hold_for_inspection",
                title="Hold for inspection",
                summary="Keep the item on hold until staff verify its condition.",
                eligible=True,
                reason=("Condition checks still need staff verification." if evidence_checks else
                        "Inspect the functional fault before choosing a recovery route." if diagnosis_hold else
                        "A safety concern is on the record. Resale stays closed until a qualified inspection clears it."),
                revenue=0.0,
                revenue_label="No sale while on hold",
                cost=0.0,
                paid=0.0,
                minutes=0,
                breakdown=[],
                actions=[
                    "Hold the item for a qualified inspection.",
                    *inspection_actions,
                    *(item["request"] for item in evidence_checks),
                    "Do not recommend resale until it is cleared.",
                ],
                parts_to_reserve=[],
            )
        )

    direct_reasons = []
    if safety_hold:
        direct_reasons.append("Safety hold.")
    if current_grade == "not_resellable" and not safety_hold:
        direct_reasons.append("Condition grade is Not resellable.")
    if blocking:
        direct_reasons.append(
            "Required fittings still missing or damaged: "
            + ", ".join(f"{line['name']} {line['part_id']} × {line['missing_qty'] + line['damaged_qty']}" for line in blocking)
        )
    if defect_types & blocking_defects:
        direct_reasons.append("A defect on the record blocks direct sale: " + ", ".join(sorted(defect_types & blocking_defects)) + ".")
    if faults and not defect_types & blocking_defects:
        direct_reasons.append("An operating fault needs diagnosis before resale.")
    if functional:
        direct_reasons.append(f"Staff reported a functional issue: {functional}")
    direct_ok = not direct_reasons
    as_is_price, as_is_label = resale_basis(current_grade) if current_grade != "not_resellable" else (None, "")
    as_is_cost = chf(assumptions.get("as_is_handling_cost") or 0)
    routes.append(
        _route(
            route_id="sell_without_repair",
            title="Sell as-is",
            summary="Sell in its current condition with a buyer disclosure.",
            eligible=direct_ok,
            reason=((f"Sold as {labels[current_grade]['label']} with each defect disclosed to the buyer." if defects
                     else f"Sold as {labels[current_grade]['label']}.") if direct_ok else " ".join(direct_reasons)),
            revenue=as_is_price,
            revenue_label=as_is_label,
            cost=as_is_cost,
            paid=paid,
            minutes=0,
            breakdown=[{"label": "Handling", "amount": as_is_cost}] if as_is_cost else [],
            actions=[
                "Check the item matches the buyer label.",
                "Attach the buyer label with the sale price.",
                "Put the item on the sales floor.",
            ],
            parts_to_reserve=[],
        )
    )

    repair_reason = f"Sold as {labels[repaired_grade]['label']} after the work."
    repair_ok = True
    if safety_hold:
        repair_ok = False
        repair_reason = "Safety hold. Do not start a repair for resale."
    elif repaired_grade == "not_resellable" and not diagnose:
        repair_ok = False
        repair_reason = "Repair would not make the item resellable."
    elif capacity <= 0:
        repair_ok = False
        repair_reason = "No free repair capacity."
    elif not needs_clean and not replacements and not diagnose:
        repair_ok = False
        repair_reason = "Nothing to clean or replace."
    elif short:
        repair_ok = False
        repair_reason = "Short of spare parts: " + "; ".join(
            f"{line['name']} {line['part_id']} needs {line['replace_qty']}, {line['available_qty']} available"
            for line in short
        )
    if diagnose and repair_ok:
        descriptions = [fault.replace("_", " ") for fault in faults]
        if functional:
            descriptions.append(functional)
        issues = ", ".join(descriptions)
        repair_actions.insert(0, f"Diagnose {issues} at the bench and estimate the work before repair.")
        repair_reason = "A functional fault needs bench diagnosis. Repair time and cost are pending."

    repaired_price, repaired_label = resale_basis(repaired_grade) if repaired_grade != "not_resellable" else (None, "")
    routes.append(
        _route(
            route_id="clean_and_repair",
            title="Clean and repair",
            summary="Clean or replace fittings, then sell.",
            eligible=repair_ok,
            reason=repair_reason,
            revenue=repaired_price,
            revenue_label=repaired_label,
            cost=None if diagnose else repair_cost,
            paid=paid,
            minutes=None if diagnose else minutes,
            breakdown=repair_breakdown,
            actions=repair_actions,
            parts_to_reserve=[
                {"part_id": line["part_id"], "name": line["name"], "qty": line["replace_qty"]}
                for line in replacements
            ],
        )
    )

    harvest_rate = float(assumptions.get("harvest_value_rate") or 0.5)
    harvestable = [line for line in lines if line["role"] != "tool" and line["intact_qty"] > 0]
    harvest_revenue = chf(sum(line["intact_qty"] * line["unit_cost"] * harvest_rate for line in harvestable))
    harvest_cost = chf(assumptions.get("harvest_handling_cost") or 0)
    if safety_hold:
        harvest_ok, harvest_reason = False, "Safety hold."
    elif not lines:
        harvest_ok, harvest_reason = False, "No fittings list for this product, so there is nothing to recover."
    elif not harvestable:
        harvest_ok, harvest_reason = False, "No intact fittings to recover."
    else:
        harvest_ok = True
        harvest_reason = f"{sum(line['intact_qty'] for line in harvestable)} intact fittings can go back into spare stock."
    routes.append(
        _route(
            route_id="recover_parts",
            title="Recover reusable parts",
            summary="Remove intact fittings for spare stock, then recycle the rest.",
            eligible=harvest_ok,
            reason=harvest_reason,
            revenue=harvest_revenue,
            revenue_label=f"Intact fittings at {harvest_rate:.0%} of their stock value",
            cost=harvest_cost,
            paid=paid,
            minutes=0,
            breakdown=[{"label": "Handling", "amount": harvest_cost}] if harvest_cost else [],
            actions=["Remove reusable fittings.", "Send the remaining material onward."],
            parts_to_reserve=[],
        )
    )

    recycling_cost = chf(assumptions.get("recycling_handling_cost") or 0)
    recycled, material_lines = material_value(product, assumptions)
    weight = sum(kg for _, kg, _ in material_lines)
    routes.append(
        _route(
            route_id="recycle",
            title="Material recycling",
            summary="Send the item to material recycling.",
            eligible=not safety_hold,
            reason="Safety hold." if safety_hold else "Always available as the last option.",
            revenue=recycled if material_lines else None,
            revenue_label=(f"Material value of {weight:g} kg" if material_lines else "No material data on record."),
            cost=recycling_cost,
            paid=paid,
            minutes=0,
            breakdown=[{"label": "Handling", "amount": recycling_cost}] if recycling_cost else [],
            actions=["Send the item to material recycling."],
            parts_to_reserve=[],
        )
    )

    if evidence_checks:
        for route in routes:
            if route["id"] != "hold_for_inspection":
                route.update(_closed(route, "Complete the remaining condition checks before choosing an action."))
    if counts_to_review:
        reason = "Recount the fittings against the current manual before selecting a disposition: " + ", ".join(counts_to_review)
        for route in routes:
            route.update(_closed(route, reason))

    eligible = [route for route in routes if route["eligible"]]
    order = [*(assumptions.get("circular_order") or CIRCULAR_ORDER)]
    position = {route_id: index for index, route_id in enumerate(order)}
    recommended, note = None, ""
    if len(eligible) == 1:
        recommended = eligible[0]
        note = "This is the only available action."
    elif eligible:
        missing = [route for route in eligible if route["net"] is None]
        priced = [r for r in eligible if r["net"] is not None]
        if not priced:
            note = (f"No recommendation yet: {', '.join(r['title'] for r in missing)} "
                    f"{'has' if len(missing) == 1 else 'have'} no price estimate.")
        else:
            tie = float(assumptions.get("recommend_tie_chf") or 0)
            best = max(route["net"] for route in priced)
            close = [route for route in priced if route["net"] >= best - tie]
            recommended = min(close, key=lambda route: position.get(route["id"], len(order)))
            if len(close) > 1:
                note = (f"The top expected returns are within {currency} {tie:g} of each other, so the action "
                        "higher in the reuse order wins: sell as-is, repair, recover parts, recycle.")
            else:
                note = "Highest expected return."
            if missing:
                note = "Best among priced actions. " + ", ".join(r["title"] for r in missing) + ": no price estimate."
    if diagnose:
        diagnostic_route = "hold_for_inspection" if diagnosis_hold or safety_hold or evidence_checks else "clean_and_repair"
        recommended = next((r for r in eligible if r["id"] == diagnostic_route), None)
        if recommended:
            note = recommended["reason"]

    return {
        "currency": currency,
        "buyback_credit": paid,
        "buyback_source": paid_source,
        "grade_label": grades(assumptions)[current_grade]["label"],
        "safety_hold": safety_hold,
        "grade": current_grade,
        "grade_confirmed": staff_grade is not None,
        "suggested_grade": suggested,
        "grade_reasons": grade_reasons,
        "grade_unsure": unsure,
        "repaired_grade": repaired_grade,
        "retail_price": retail,
        "prepared_sale_price": repaired_price,
        "as_is_sale_price": as_is_price,
        "recommended_route_id": None if recommended is None else recommended["id"],
        "recommendation_basis": "diagnosis" if diagnose and recommended else "net",
        "recommendation_note": note,
        "routes": routes,
        "lines": lines,
        "minutes": None if diagnose else minutes,
        "assumption_note": " ".join(filter(None, (assumptions.get("note"), assumptions.get("valuation_note")))),
        "repair_capacity_free": capacity,
    }


def route_by_id(result: dict, route_id: str) -> dict | None:
    for route in result["routes"]:
        if route["id"] == route_id:
            return route
    return None


CIRCULAR_ORDER = ("sell_without_repair", "clean_and_repair", "recover_parts", "recycle")


def _closed(route: dict, reason: str) -> dict:
    return dict(eligible=False, reason=reason, revenue=None, cost=None, net=None, after_buyback=None,
                minutes=None, breakdown=[], actions=[], parts_to_reserve=[])


def _route(
    *,
    route_id: str,
    title: str,
    summary: str,
    eligible: bool,
    reason: str,
    revenue: float | None,
    revenue_label: str,
    cost: float | None,
    paid: float,
    minutes: float | None,
    breakdown: list[dict],
    actions: list[str],
    parts_to_reserve: list[dict],
) -> dict:
    noun = {"recover_parts": "Parts value", "recycle": "Material value"}.get(route_id, "Sale value")
    base = {"id": route_id, "title": title, "summary": summary, "revenue_label": revenue_label, "revenue_noun": noun}
    if not eligible:
        return {**base, "reason": reason, **_closed(base, reason)}
    net = None if revenue is None or cost is None else chf(revenue - cost)
    return {
        **base,
        "eligible": True,
        "reason": reason,
        "revenue": None if revenue is None else chf(revenue),
        "cost": None if cost is None else chf(cost),
        "net": net,
        "after_buyback": None if net is None else chf(net - paid),
        "minutes": minutes,
        "breakdown": breakdown,
        "actions": actions,
        "parts_to_reserve": parts_to_reserve,
    }
