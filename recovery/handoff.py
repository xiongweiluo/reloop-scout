"""Which team takes over each recovery action, and what finishing it means.

The desk assesses an item and hands it off. The receiving team does the work
from Team work orders. Team names are prototype assumptions, not IKEA records.
"""

RECOVERY_WORKSHOP = "Recovery workshop"
CIRCULAR_HUB = "Circular Hub"
SPARE_PARTS = "Spare parts stock"
WAREHOUSE = "Warehouse and recycling"
TEAMS = (RECOVERY_WORKSHOP, CIRCULAR_HUB, SPARE_PARTS, WAREHOUSE)

_ROUTES = {
    "hold_for_inspection": dict(
        team=RECOVERY_WORKSHOP,
        task="Inspect the item and record a result for each open check.",
        done="Every check has a result and the inspection outcome is recorded.",
        next="Passed: the desk chooses a new action. Failed: the item stays on hold.",
        button="Send to inspection",
    ),
    "clean_and_repair": dict(
        team=RECOVERY_WORKSHOP,
        task="Clean the item and replace the reserved fittings.",
        done="The work is finished and the item passes its final check.",
        next="Circular Hub writes the buyer label and puts the item on sale.",
        button=f"Send to {RECOVERY_WORKSHOP}",
    ),
    "sell_without_repair": dict(
        team=CIRCULAR_HUB,
        task="Attach the buyer label and put the item on sale.",
        done="The item is labelled and on the sales floor.",
        next="Nothing further. The order closes.",
        button=f"Send to {CIRCULAR_HUB}",
    ),
    "recover_parts": dict(
        team=RECOVERY_WORKSHOP,
        task="Remove the intact fittings and record their actual quantities in the store’s spare parts ledger.",
        done=f"The counted fittings have an entry in the store’s {SPARE_PARTS} ledger.",
        next=f"{WAREHOUSE} takes the remaining material.",
        button=f"Send to {RECOVERY_WORKSHOP}",
    ),
    "recycle": dict(
        team=WAREHOUSE,
        task="Sort the item by material and send it for recycling.",
        done="The item has left the store for recycling.",
        next="Nothing further. The order closes.",
        button=f"Send to {WAREHOUSE}",
    ),
}


def handoff(route_id):
    """Team, task, finishing condition, next stop and button label for an action."""
    return dict(_ROUTES.get(route_id) or dict(team=RECOVERY_WORKSHOP, task="", done="", next="",
                                              button=f"Send to {RECOVERY_WORKSHOP}"))


def team_for(route_id):
    return handoff(route_id)["team"]


ORIGINS = {"internal_recovery": "Internal recovery", "customer_buyback": "Customer buyback"}


def item_origin(case):
    case = case or {}
    if case.get("origin") in ORIGINS:
        return case["origin"]
    if case.get("channel") == "customer_buyback":
        return "customer_buyback"
    # Older physical intakes all used the same desk channel regardless of source.
    return None if case.get("intake_id") else case.get("channel")


def has_seller(case):
    """Items dropped off by a customer have a seller to pay. Internal recovery items do not."""
    return item_origin(case) == "customer_buyback"
