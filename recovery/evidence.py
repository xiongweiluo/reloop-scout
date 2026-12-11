"""Decision-changing photo checks and the staff findings that resolve them."""

from uuid import uuid4

from recovery.decisions import describes_operating_fault
from recovery.ownership import assignments, local_checks, local_defects, local_photos, scope_pending
from recovery.release import OPTIONAL_REQUIREMENTS, PREVIOUS_PANEL_WORDING, minimum_requirements


def check_title(check):
    rule = check.get("requirement")
    if rule == "component_scope":
        return "Confirm included fittings"
    if rule == "disposition_review" and check.get("catalogue_only"):
        return "Inspect the item for its intended use"
    return check.get("unknown") or (rule or "Inspection check").replace("_", " ").capitalize()


def functional_findings(packet):
    return [c["findings"][-1]["finding"] for c in local_checks(packet)
            if c.get("findings") and c["status"] != "verified"
            and (c["findings"][-1].get("functional_issue") or
                 (c["status"] == "failed" and describes_operating_fault(c["findings"][-1]["finding"])))]


def outstanding(packet):
    return [c for c in local_checks(packet) if not cleared(c)]


def cleared(check):
    if not check.get("findings"):
        return False
    finding = check["findings"][-1]
    if not finding.get("finding") or not finding.get("employee") or finding.get("outcome") != check["status"]:
        return False
    if check["status"] == "not_applicable":
        return bool(check.get("catalogue_condition")) and check.get("requirement") in OPTIONAL_REQUIREMENTS
    return check["status"] == "verified"


def release_gaps(product, packet):
    gaps = outstanding(packet)
    if scope_pending(packet):
        gaps.append({"request": "Confirm which photos and findings belong to this item."})
    checks = local_checks(packet)
    try:
        requirements = minimum_requirements(product)
    except ValueError as exc:
        return [*gaps, {"request": str(exc)}]
    for rule, condition in requirements.items():
        accepted = {condition}
        if rule in PREVIOUS_PANEL_WORDING:
            accepted.add(PREVIOUS_PANEL_WORDING[rule])
        if not any(c.get("requirement") == rule and c.get("catalogue_condition") in accepted for c in checks):
            gaps.append({"requirement": rule, "request": condition})
    return gaps


def inspection_conclusions(inspection, product=None):
    """Describe only evidence present at the time of the assessment."""
    packet = inspection.get("photo_evidence")
    confirmed, pending = [], []
    if inspection.get("identity_confirmed"):
        confirmed.append(f"Article {inspection['article_id']} matched by staff.")
    if inspection.get("checklist_confirmed"):
        missing = sum(inspection.get("missing_qty", {}).values())
        damaged = sum(inspection.get("damaged_qty", {}).values())
        if inspection.get("missing_qty") or inspection.get("damaged_qty"):
            confirmed.append(f"Fitting count confirmed · {missing} missing · {damaged} damaged.")
    for check in local_checks(packet):
        latest = (check.get("findings") or [{}])[-1]
        title = check_title(check)
        if cleared(check) or (check["status"] == "failed" and latest.get("outcome") == "failed"
                              and latest.get("employee") and latest.get("finding")):
            outcome = {"failed": "Issue found", "verified": "Verified", "not_applicable": "Not applicable"}[check["status"]]
            confirmed.append(f"{title} · {outcome} · {latest['finding']}")
        elif check["status"] == "unable_to_verify":
            pending.append(f"{title} · Unable to verify · {latest.get('finding') or check['request']}")
        else:
            pending.append(f"{title} · {check['request']}")
    if product:
        pending.extend(gap["request"] for gap in release_gaps(product, packet) if not gap.get("id"))
    elif not packet:
        pending.append("No physical check record is available for this assessment.")
    pending.extend(f"Customer statement · {claim}" for claim in inspection.get("seller_claims", []))
    for defect in inspection.get("defects", []):
        if defect.get("source") == "staff_report" and (defect.get("evidence_ref") or {}).get("employee"):
            confirmed.append(f"Staff observation · {defect['type'].replace('_', ' ')} · {defect['location']}")
    return {"confirmed": confirmed, "pending": pending}


def approval_photos(packet):
    digests = set(local_photos(packet).values())
    for entry in (packet or {}).get("manual_notes", []):
        digests.update(photo["digest"] for photo in entry["photos"])
    for defect in local_defects(packet):
        digests.update(defect.get("supporting_photos", {}).values())
        digest = (defect.get("evidence_ref") or {}).get("sha256")
        if digest:
            digests.add(digest)
    for check in local_checks(packet):
        digests.update(ref["sha256"] for ref in check.get("photo_sources", []))
        if cleared(check):
            digests.update(check["findings"][-1].get("photos", {}).values())
    return digests


def _observations(source):
    return {(d["type"], d["location"], d.get("photo_label"), d.get("note"))
            for d in source.get("defects", [])}


def add_assessment(packet, *, article, intake, photos, report, at, requirements=None):
    """Append a source record. A new photo or article makes previous clearances stale."""
    packet = packet or {"revision": 0, "assessments": [], "checks": []}
    source = {"article": article, "intake": intake, "photos": photos, "at": at, **report}
    previous = packet["assessments"][-1] if packet["assessments"] else None
    source_number = len(packet["assessments"]) + 1
    if previous and (any(previous[k] != source[k] for k in ("article", "photos", "intake"))
                     or _observations(previous) != _observations(source)):
        for check in packet["checks"]:
            check["status"] = "pending"
    previous_owners = assignments(packet)
    packet["assessments"].append(source)
    requirements = requirements or {}
    proposals = report.get("proposed_owners", {})
    hints = {"photo:" + label: previous_owners["photo:" + label] for label, digest in photos.items()
             if previous and previous["photos"].get(label) == digest and "photo:" + label in previous_owners}
    hints.update({"photo:" + k: v for k, v in proposals.get("photos", {}).items()})
    hints.update({f"defect:{i}": v for i, v in enumerate(proposals.get("defects", []))})
    requests = list(report["checks"])
    represented = {c.get("requirement") for c in (*packet["checks"], *requests)}
    for key, condition in requirements.items():
        if key not in represented:
            requests.append(dict(requirement=key, unknown=key.replace("_", " ").capitalize(),
                                 request=condition, pass_when=condition,
                                 decision="Keep on hold until all applicable release conditions are verified.",
                                 supplied_by_catalogue=True))
    for i, request in enumerate(requests):
        details = {k: request[k] for k in ("unknown", "request", "decision", "requirement", "pass_when") if k in request}
        rule = details.get("requirement")
        if rule in requirements:
            details["catalogue_condition"] = requirements[rule]
        # A later report may narrow a question but cannot erase an outstanding acceptance condition.
        match = next((c for c in packet["checks"]
                      if all(c.get(k, "").casefold() == v.casefold() for k, v in details.items())
                      or (rule in requirements and c.get("requirement") == rule and c.get("catalogue_only"))
                      or (c["id"] == request.get("existing_check_id")
                          and (not c.get("pass_when") or c.get("pass_when") == details.get("pass_when"))
                          and c.get("requirement", "other") == details.get("requirement", "other"))), None)
        if match is None:
            match = {**details, "id": str(uuid4()), "status": "pending", "findings": [], "sources": []}
            packet["checks"].append(match)
        elif any(match.get(k) != value for k, value in details.items()):
            match.update(details, status="pending")
        if request.get("supplied_by_catalogue"):
            match["catalogue_only"] = True
        else:
            match.pop("catalogue_only", None)
        if i < len(proposals.get("checks", [])):
            hints["check:" + match["id"]] = proposals["checks"][i]
        references = request.get("photo_labels", [])
        if any(label not in photos for label in references):
            raise ValueError("A check cites an image outside this assessment.")
        match.setdefault("photo_sources", []).extend(
            {"assessment": source_number, "label": label, "sha256": photos[label]} for label in dict.fromkeys(references))
        if source_number not in match["sources"]:
            match["sources"].append(source_number)
    for check in packet["checks"]:
        condition = requirements.get(check.get("requirement"))
        if condition and condition != check.get("catalogue_condition"):
            check.update(catalogue_condition=condition, status="pending")
    source["ownership_hints"] = hints
    packet["revision"] += 1
    return packet
