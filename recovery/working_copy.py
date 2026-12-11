"""Three-way reconciliation of edits to a registered item's working copy."""
from copy import deepcopy

from recovery.review import ReviewConflict


class WorkingCopyConflict(ReviewConflict):
    def __init__(self, fields, latest):
        super().__init__("Another window edited the same information.")
        self.fields = fields
        self.latest = latest


def merge_progress(base, mine, latest, choices=None):
    conflicts = {}
    choices = choices or {}
    absent = object()

    def combine(path, old, local, saved):
        if local == saved or saved == old:
            return local
        if local == old:
            return saved
        if path == ("step",):
            return local
        if path == ("counts",) and all(isinstance(value, list) for value in (old, local, saved)):
            by_part = [{row["Number"]: row for row in rows} for rows in (old, local, saved)]
            # The first visit renders catalogue rows initialized to zero.
            # Treat those defaults as the base when two first-time counts overlap.
            for part in (by_part[1].keys() & by_part[2].keys()) - by_part[0].keys():
                by_part[0][part] = dict(by_part[1][part], Missing=0, Damaged=0)
            return list(combine(("fittings",), *by_part).values())
        if path == ("valuation",):
            compatible = False  # Keep the offer, grade and refund record from the same confirmation.
        elif path == ("ai_draft",):
            compatible = all(isinstance(v, dict) for v in (local, saved)) and local.get("key") == saved.get("key")
        else:
            compatible = True
        if compatible and isinstance(local, dict) and isinstance(saved, dict) and (old is absent or isinstance(old, dict)):
            prior = {} if old is absent else old
            merged = {}
            for k in dict.fromkeys([*saved, *local, *prior]):
                value = combine((*path, k), prior.get(k, absent), local.get(k, absent), saved.get(k, absent))
                if value is not absent:
                    merged[k] = value
            return merged
        if path in choices:
            return local if choices[path] == "mine" else saved
        conflicts[path] = (None if local is absent else local, None if saved is absent else saved)
        return saved

    # A new work-order cycle owns a distinct assessment and count.
    if latest.get("cycle") != base.get("cycle") and mine.get("cycle") != latest.get("cycle") and any(
        mine.get(k) != base.get(k) for k in mine if k != "step"
    ):
        if ("assessment cycle",) not in choices:
            raise WorkingCopyConflict({("assessment cycle",): (mine, latest)}, latest)
        if choices[("assessment cycle",)] == "mine":
            raise ReviewConflict("A new assessment cycle has started. Use its saved version to continue.")
        return deepcopy(latest)

    result = combine((), base, mine, latest)
    if conflicts:
        raise WorkingCopyConflict(conflicts, latest)
    result = deepcopy(result)
    if mine.get("counts") != latest.get("counts"):
        # A confirmation applies only to the exact set of counts that window saw.
        result["confirmed"] = any(result.get("counts") == side.get("counts") and side.get("confirmed", False)
                                  for side in (mine, latest))
    return result
