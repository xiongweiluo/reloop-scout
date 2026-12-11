"""Employee-confirmed ownership of evidence in a physical intake."""

import hashlib
import json

CURRENT = "this component"
SHARED = "shared view"
BACKGROUND = "background"
UNKNOWN = "unresolved"


def entries(packet):
    source = packet["assessments"][-1]
    items = {"photo:" + label: label for label in source["photos"]}
    for i, defect in enumerate(source["defects"]):
        items[f"defect:{i}"] = f"{defect['type']} · {defect['location']} · {defect.get('photo_label', '')}"
    items.update({"check:" + c["id"]: c["request"] for c in packet["checks"]})
    return items


def assignments(packet):
    scope = (packet or {}).get("ownership", {})
    if scope.get("assessment") == len((packet or {}).get("assessments", [])):
        return scope["assignments"]
    return {}


def scope_pending(packet):
    if not packet:
        return False
    scope = packet.get("ownership", {})
    prior_exceptions = any(owner != CURRENT for owner in scope.get("assignments", {}).values())
    if not (packet["assessments"][-1].get("review_ownership") or prior_exceptions):
        return False
    owners = assignments(packet)
    return any(owners.get(key, UNKNOWN) == UNKNOWN for key in entries(packet))


def local_checks(packet):
    owners = assignments(packet)
    return [c for c in (packet or {}).get("checks", []) if
            owners.get("check:" + c["id"], CURRENT) in (CURRENT, UNKNOWN)]


def local_defects(packet):
    owners = assignments(packet)
    return [d for i, d in enumerate(packet["assessments"][-1]["defects"])
            if owners.get(f"defect:{i}", CURRENT) in (CURRENT, UNKNOWN)]


def validate_owners(packet, owners, siblings, note):
    source = packet["assessments"][-1]
    if set(owners) != set(entries(packet)):
        raise ValueError("Review the ownership of every photo, defect and check.")
    for key, target in owners.items():
        options = {CURRENT, UNKNOWN, BACKGROUND, *siblings}
        if key.startswith("photo:"):
            options.add(SHARED)
        if target not in options:
            raise ValueError("Choose a component in this intake or a valid ownership status.")
        if target != CURRENT and not note.strip():
            raise ValueError("Explain shared, excluded or unresolved evidence.")
    for c in packet["checks"]:
        target = owners["check:" + c["id"]]
        if c.get("catalogue_condition") and target not in (CURRENT, UNKNOWN):
            raise ValueError("The mandatory component check stays on this work order.")
        for ref in c.get("photo_sources", []):
            if ref["sha256"] == source["photos"].get(ref["label"]):
                validate_link(target, owners["photo:" + ref["label"]])
    for i, defect in enumerate(source["defects"]):
        ref = defect.get("evidence_ref", {})
        label = defect.get("photo_label")
        if label in source["photos"] and ref.get("sha256", source["photos"][label]) == source["photos"][label]:
            validate_link(owners[f"defect:{i}"], owners["photo:" + label])


def validate_link(owner, photo_owner):
    # A shared overview can contain both received components and background objects.
    if owner != UNKNOWN and photo_owner not in (SHARED, owner):
        raise ValueError("A cited photo must cover the assigned component. Mark mixed views as shared.")

def local_photos(packet):
    owners = assignments(packet)
    return {label: digest for label, digest in packet["assessments"][-1]["photos"].items()
            if owners.get("photo:" + label, CURRENT) in (CURRENT, SHARED, UNKNOWN)}

def delivery_fingerprint(packet, key):
    """A repeat assessment can cite the same already-delivered evidence."""
    source = packet["assessments"][-1]
    kind, item = key.split(":", 1)
    if kind == "photo":
        identity = [kind, item, source["photos"][item]]
    elif kind == "defect":
        d = source["defects"][int(item)]
        identity = [kind, d["type"], d["location"], d.get("note"), d.get("photo_label"),
                    d.get("source"), (d.get("evidence_ref") or {}).get("sha256")]
    else:
        c = next(c for c in packet["checks"] if c["id"] == item)
        identity = [kind, c["id"], c["request"], c.get("pass_when"),
                    sorted({p["sha256"] for p in c.get("photo_sources", [])})]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()
