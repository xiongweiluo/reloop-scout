"""Shared assessment steps, prerequisites and resume rules."""
from recovery.evidence import release_gaps

# Step IDs are stored in employee registrations. Keep existing IDs when changing display order.
STEP_TITLES = {0: "Item overview", 1: "Match product", 2: "Photos & condition", 3: "Check fittings",
               4: "Choose action", 5: "Hand off"}


def next_assessment_task(product, packet, *, matched, counted, draft):
    pending = assessment_prerequisite(matched=matched, counted=counted, draft=draft)
    if pending and pending[0] in (1, 2):
        return pending[0], STEP_TITLES[1] if pending[0] == 1 else pending[2]
    if release_gaps(product, packet):
        return 2, "Review item condition"
    if pending:
        return 3, "Confirm fitting count"
    return 4, "Choose action"


def restored_step(step):
    if step == 6:
        return 2  # Manual checks moved to Photos & condition.
    return step if step in STEP_TITLES else 0


def assessment_prerequisite(*, matched, counted, draft, running=False):
    if not matched:
        return 1, "Match the product to its label first.", "Go to product matching"
    if running:
        return 2, "Photo review is still running.", "View photo review"
    if draft:
        return 2, "Review the findings before confirming this order.", "Review photo findings"
    if not counted:
        return 3, "Confirm the fittings count first.", "Go to fittings count"
    return None
