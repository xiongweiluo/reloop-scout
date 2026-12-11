"""Validate staff-confirmed intake amounts and preserve issued refund receipts."""
from math import isfinite

from recovery.handoff import has_seller
from recovery.review import ReviewConflict
from recovery.valuation import buyback_offer


def issued_receipt(case):
    if receipt := case.get("refund_receipt"):
        return receipt
    historical = case.get("progress", {}).get("valuation") or {}
    if historical.get("refund_issued"):
        return dict(historical["refund_issued"], amount=historical["offer"], grade=historical["grade"])
    return None


def confirm_offer(case, valuation, catalog):
    amount = valuation.get("offer")
    if type(amount) not in (int, float) or not isfinite(amount) or amount < 0:
        raise ReviewConflict("Enter a valid non-negative offer.")
    receipt = issued_receipt(case)
    if receipt:
        if amount != receipt["amount"]:
            raise ReviewConflict("Use the amount already issued for this item.")
        case["refund_receipt"] = receipt
    elif has_seller(case):
        reference = buyback_offer(catalog.product(case["article_id"]), catalog.assumptions, valuation["grade"])
        if valuation["grade"] == "not_resellable":
            within_range = amount == 0
        else:
            within_range = reference and reference["low"] <= amount <= reference["high"]
        if not within_range and not (valuation.get("offer_reason") or "").strip():
            raise ReviewConflict("Record the reason for an offer outside the reference range.")
    elif amount:
        raise ReviewConflict("Internal recovery has no customer payment.")
    return dict(valuation, refund_issued=receipt)
