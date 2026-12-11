"""Short desk notes generated from the case, so the screen reads clearly on video."""

from __future__ import annotations

from recovery.decisions import route_by_id


def desk_note(
    step: str,
    *,
    case: dict,
    product: dict,
    parts: list[dict],
    evaluation: dict | None,
    identity_confirmed: bool,
    checklist_confirmed: bool,
) -> str:
    article_id = product.get("article_id") or case.get("article_id")
    manual_id = product.get("manual_id") or ""
    hidden = [part for part in parts if not part.get("visible_in_photo")]
    if step == "identity":
        manual = f", manual {manual_id}" if manual_id else ""
        if identity_confirmed:
            return f"Product matched to article number {article_id}{manual}. Continue to Photos & condition."
        return "Scan the furniture label or enter its article number. Check the product name and variant before confirming the match."
    if step == "evidence":
        if hidden:
            sample = hidden[0]
            return (
                f"Photos can support marks you can see, such as a stain. "
                f"{sample['name']} {sample['part_id']} is hidden, so the photo cannot confirm it. Count it on the checklist."
            )
        return "Use the photos for marks you can see. Confirm every fitting under Check fittings."
    if step == "parts":
        if checklist_confirmed:
            return "Fittings count confirmed. The action estimates use these quantities."
        return "Count missing and damaged fittings, including concealed fittings. Confirm the count when you finish."
    if step == "manual":
        return "Check the item in person. Record each result and add any other observations or photos before choosing an action."
    if step == "decision" and evaluation is not None:
        recommended = route_by_id(evaluation, evaluation.get("recommended_route_id"))
        direct = route_by_id(evaluation, "sell_without_repair")
        if recommended is None:
            if any(route["eligible"] for route in evaluation["routes"]):
                return "Some actions have no revenue estimate. Review the condition checks before choosing an action."
            return "No action is available yet."
        if recommended["id"] == "hold_for_inspection":
            return "Keep this item on hold. Open Photos & condition to see what still needs inspection. Sending it to inspection reserves zero parts."
        sentence = (
            f"{recommended['title']} has the highest net recovery, "
            f"{evaluation['currency']} {recommended['net']:.2f}."
        )
        if direct is not None and not direct["eligible"]:
            sentence += " Direct sale stays closed. " + direct["reason"]
        if not checklist_confirmed:
            sentence += " This is a preview until you confirm the fittings count."
        return sentence
    if step == "inspection":
        return ("The work order is on hold. Record the outstanding findings and the inspection result "
                "under Review work order. Sending an item to inspection reserves no fittings.")
    if step == "ticket":
        return (
            "Save a draft to return to it later. Approval sends the work order to the team and reserves the listed parts. "
            "The item is not released for sale until inspection is closed."
        )
    return "Check the staff notes, then match the product to its furniture label."
