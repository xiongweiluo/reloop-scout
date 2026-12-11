"""Present component evidence and record staff findings against the reviewed revision."""
import json

import streamlit as st

from recovery.evidence import check_title, cleared, outstanding
from recovery.ownership import BACKGROUND, CURRENT, SHARED, UNKNOWN, assignments, entries, local_checks, local_photos, scope_pending
from recovery.presentation import buffered_text, case_label, reference_thumbnail, zoom_image
from recovery.review import ReviewConflict
from recovery.release import FITTING_REQUIREMENTS, OPTIONAL_REQUIREMENTS


def show_evidence(packet, store=None, *, location="assessment"):
    source = packet["assessments"][-1]
    st.markdown("#### Photos and inspection findings")
    heading = {"vision": "AI photo observations", "staff_checklist": "Staff checklist", "staff_assignment": "Findings from another item",
               "staff_observation": "Staff observation"}.get(source.get("origin", "vision"), "Photo summary")
    st.write(f"**{heading}**", source["summary"])
    if "staff_review" in source:
        st.caption("AI damage suggestions reviewed by staff. Hands-on checks are recorded below.")
    for claim in source.get("seller_claims", []):
        st.write("Customer notes (unverified)", claim)
    if source.get("seller_source"):
        st.caption("Source of customer notes · " + source["seller_source"])
    note, delimiter, serialized = source["intake"].partition(" {")
    try:
        context = json.loads("{" + serialized) if delimiter else {}
    except ValueError:
        note, context = source["intake"], {}
    if note.strip() and note.strip() != "New physical intake.":
        st.text(note.strip())
    if isinstance(context, dict):
        for observation in context.get("reported_defects", []):
            details = (observation.get("type", "").replace("_", " "), observation.get("location"),
                       observation.get("note"), observation.get("photo_label"))
            st.text("Receiving note · " + " · ".join(filter(None, details)))
        if context.get("functional_notes"):
            st.text("Reported functional issue · " + context["functional_notes"])
    if source["photos"]:
        with st.expander("Photo references"):
            for label, digest in source["photos"].items():
                st.caption(f"{label} · {digest}")
    if "model_photo_labels" in source:
        st.caption("Photos reviewed by AI · " + ", ".join(source["model_photo_labels"]))
    if suggestions := source.get("advisory_checks", []):
        with st.expander(f"Suggested follow-up ({len(suggestions)})"):
            for suggestion in suggestions:
                st.write(suggestion["request"])
                if suggestion.get("photo_labels"):
                    st.caption("Photos · " + ", ".join(suggestion["photo_labels"]))
    ownership = packet.get("ownership")
    if assignments(packet):
        with st.expander("Item assignments"):
            st.write(ownership["employee"], ownership["note"])
            st.table([{"Photo or finding": name, "Item": assignments(packet).get(key, UNKNOWN)}
                      for key, name in entries(packet).items()])
    for check in local_checks(packet):
        status = check_status(check)
        with st.expander(f"{status} · {check_title(check)}"):
            if check.get("request") != check.get("pass_when"):
                st.write("Inspection task", check["request"])
            if condition := check.get("pass_when"):
                st.write("Condition to verify", condition)
            if check.get("catalogue_condition") and check["catalogue_condition"] != check.get("pass_when"):
                st.write("Catalogue requirement", check["catalogue_condition"])
            st.write("Decision affected", check["decision"])
            for ref in check.get("photo_sources", []):
                st.caption(f"Assessment {ref['assessment']} · {ref['label']} · {ref['sha256'][:12]}")
            for record in reversed(check["findings"]):
                label = CHECK_LABELS.get(record["outcome"], record["outcome"])
                st.write(f"{record['employee']} · {label} · {record['finding']}")
                st.caption(" · ".join([record["at"], *record.get("photos", {})]))

    show_manual_notes(packet, store)
    if store:
        history = st.expander("View source photographs and assessment history", key=f"history_{location}_{st.session_state.epoch}", on_change="rerun")
        if not history.open:
            return
        with history:
            for number, assessment in enumerate(packet["assessments"], 1):
                st.write(f"**Assessment {number}** · {assessment['at']}")
                st.write(assessment["summary"])
                for label, digest in assessment["photos"].items():
                    image = store.archived_photo(digest)
                    if image:
                        zoom_image(image, f"{label} · {digest[:12]}", width=260)
                    else:
                        st.caption(f"{label} · archived image unavailable ({digest[:12]})")
                for check in assessment["checks"]:
                    st.write(check["request"])


CHECK_LABELS = {
    "verified": "Checked and OK",
    "failed": "Issue found",
    "unable_to_verify": "Unable to verify",
    "not_applicable": "Not applicable",
}


def check_status(check):
    if check.get("status") in ("failed", "unable_to_verify") or cleared(check):
        return CHECK_LABELS[check["status"]]
    return "Awaiting verification"


def _evidence_preview(store, label, digest):
    raw = store.archived_photo(digest)
    preview = reference_thumbnail(raw) if raw else None
    if preview:
        zoom_image(raw, label, width=150, preview=preview)
    else:
        st.caption(f"{label} · preview unavailable")


def ownership_form(store, catalog, case, packet, location):
    siblings = [c["case_id"] for c in catalog.cases
                if case.get("intake_id") and c.get("intake_id") == case["intake_id"] and c["case_id"] != case["case_id"]]
    has_exceptions = any(owner != CURRENT for owner in assignments(packet).values())
    if not (siblings or scope_pending(packet) or has_exceptions or case.get("photo_paths")):
        return
    previous = assignments(packet)
    labels = {identifier: case_label(catalog, catalog.case(identifier)) for identifier in siblings}
    labels[case["case_id"]] = case_label(catalog, case)
    owner_labels = {**labels, CURRENT: labels[case["case_id"]]}
    feedback = st.session_state.get(f"saved_ownership_{case['case_id']}")
    if feedback and feedback["revision"] == packet["revision"]:
        st.success(feedback["message"])
        for target in feedback["targets"]:
            if st.button(f"View assigned findings · {labels[target]}", key=f"transferred_{location}_{target}"):
                st.session_state.pending_case = target
                st.session_state.pending_case_step = 2
                st.rerun()
    with st.expander("Assign photos and findings to items", expanded=scope_pending(packet)):
        if not previous and packet["assessments"][-1].get("ownership_hints"):
            st.caption("Review the AI’s proposed assignments, then save the item each photo or finding belongs to.")
        st.caption("Choose the item each photo, damage note or check belongs to. "
                   "Choose Shared view for photos showing several items. Record condition check results separately.")
        with st.form(f"scope_{location}_{case['case_id']}_{packet['revision']}"):
            owners = {}
            required = {"check:" + c["id"] for c in packet["checks"] if c.get("catalogue_condition")}
            source = packet["assessments"][-1]
            group = None
            for key, label in entries(packet).items():
                kind, identifier = key.split(":", 1)
                if kind != group:
                    st.markdown("#### " + {"photo": "Which item is shown?", "defect": "Which item has this damage?", "check": "Which item needs this check?"}[kind])
                    group = kind
                if kind == "photo":
                    references = [(label, source["photos"][label])]
                elif kind == "defect":
                    defect = source["defects"][int(identifier)]
                    photo = defect.get("photo_label")
                    digest = (defect.get("evidence_ref") or {}).get("sha256") or source["photos"].get(photo)
                    references = [(photo, digest)] if photo and digest else []
                else:
                    check = next(c for c in packet["checks"] if c["id"] == identifier)
                    references = [(r["label"], r["sha256"]) for r in check.get("photo_sources", [])]
                field = st
                if references:
                    pictures, field = st.columns([1, 3])
                    with pictures:
                        for name, digest in dict.fromkeys(references):
                            _evidence_preview(store, name, digest)
                options = [CURRENT, UNKNOWN] if key in required else [CURRENT, UNKNOWN, BACKGROUND, *siblings]
                if key.startswith("photo:"):
                    options.append(SHARED)
                hint = packet["assessments"][-1].get("ownership_hints", {}).get(key, CURRENT)
                default = previous.get(key, hint if hint in options else UNKNOWN)
                owners[key] = field.selectbox(f"{key.split(':')[0].title()} · {label}", options,
                    index=options.index(default), key=f"owner_{location}_{case['case_id']}_{len(packet['assessments'])}_{key}",
                    format_func=lambda owner: owner_labels.get(owner, owner))
            who = st.text_input("Reviewed by")
            note = st.text_area("Assignment notes", placeholder="Describe which item is in each shared view and which objects to ignore.")
            apply = st.form_submit_button("Save item assignments")
        if apply:
            try:
                saved = store.confirm_ownership(case["case_id"], owners, who, note, packet["revision"])
            except ReviewConflict as exc:
                st.warning(str(exc))
            else:
                targets = sorted(set(owners.values()).intersection(siblings))
                message = f"Saved item assignments for {labels[case['case_id']]}."
                if targets:
                    message += " Linked findings to " + ", ".join(labels[target] for target in targets) + "."
                st.session_state[f"saved_ownership_{case['case_id']}"] = {
                    "message": message, "targets": targets, "revision": saved["revision"],
                }
                st.rerun()


def check_form(store, case_id, packet, location):
    checks = {c["id"]: c for c in local_checks(packet)}
    if not checks:
        return
    key = f"verify_{location}_{case_id}_{packet['revision']}"
    physical = location == "manual"
    ordered = sorted(checks, key=lambda item: (
        checks[item]["status"] != "pending", cleared(checks[item])))
    focus = st.session_state.pop("focus_check", None)
    if focus in checks:
        st.session_state[f"{key}_selection"] = focus
    recorded_count = sum(c["status"] != "pending" for c in checks.values())
    if physical:
        verified = sum(c["status"] == "verified" and cleared(c) for c in checks.values())
        waiting = len(outstanding(packet))
        st.progress(recorded_count / len(checks),
                    text=f"{recorded_count} of {len(checks)} recorded · {verified} verified · {waiting} still need attention")
        for c in outstanding(packet):
            st.caption(f"{check_title(c)} · {check_status(c)}")
    else:
        st.markdown("#### Record a staff finding")
    receipt_key = f"finding_receipt_{case_id}"
    receipt = st.session_state.get(receipt_key)
    if receipt and receipt["revision"] == packet["revision"]:
        st.info(receipt["message"])
    editor = st.expander("Revisit a recorded check") if physical and not outstanding(packet) else st.container()
    with editor:
        selected = st.selectbox("Condition check", ordered, key=f"{key}_selection",
                                format_func=lambda k: f"{check_title(checks[k])} · {check_status(checks[k])}")
        check = checks[selected]
        with st.container(key=f"{key}_{selected}"):
            instruction = {
                "component_scope": "Which fittings came with this item? List the fittings you can verify, or record that the item arrived on its own.",
                "edge_and_core": "Check the affected corner and edge for looseness, cracks, swelling or sharp edges.",
                "mounting_face": "Check the hinge mounting points for loose or damaged screw holes.",
                "disposition_review": "Check the item's condition and how it works. Record what you tested and what you could not verify.",
            }.get(check.get("requirement"), check["request"])
            st.write(instruction)
            if packet.get("fitting_issues") and check.get("requirement") in FITTING_REQUIREMENTS and check["status"] == "pending":
                st.info("Verify the current count and document what needs replacement. " + " · ".join(
                    f"{part} — {m} missing, {d} damaged" for part, (m, d) in packet["fitting_issues"].items()))
            if check.get("findings"):
                last = check["findings"][-1]
                st.caption(f"Last recorded by {last['employee']} · {last['finding']}")
            with st.expander("Check details"):
                if instruction != check["request"]:
                    st.caption(check["request"])
                if check.get("pass_when"):
                    st.caption("Pass condition · " + check["pass_when"])
                if check.get("catalogue_condition") not in (None, check.get("pass_when")):
                    st.caption("Catalogue requirement · " + check["catalogue_condition"])
            for label, digest in dict.fromkeys((ref["label"], ref["sha256"]) for ref in check.get("photo_sources", [])):
                _evidence_preview(store, label, digest)
            outcomes = ["verified", "failed", "unable_to_verify"]
            if check.get("catalogue_condition") and check.get("requirement") in OPTIONAL_REQUIREMENTS:
                outcomes.append("not_applicable")
            outcome = st.radio("Check result", outcomes, index=None, horizontal=physical, format_func=CHECK_LABELS.get,
                               key=f"{key}_{selected}_outcome")
            finding = buffered_text(case_id, "finding_" + selected, "What did you check and find?", multiline=True,
                                   placeholder="For example, the top hinge screw hole is chipped. If you could not check it, say why.")
            functional = st.checkbox("The problem affects how this item works", key=f"{key}_{selected}_functional",
                                     help="Select Issue found to record a functional issue.")
            with st.expander("Add photo evidence (optional)"):
                st.caption("Use a photo that shows this specific area or finding.")
                photos = local_photos(packet)
                labels = st.multiselect("Supporting photos (optional)", list(photos),
                                        key=f"{key}_{selected}_photos") if photos else []
                uploads = st.file_uploader("New evidence photos", type=["jpg", "jpeg", "png", "webp"],
                                           accept_multiple_files=True, key=f"{key}_{selected}_uploads")
            saved = st.button("Record check finding", key=f"{key}_{selected}_save", type="primary" if physical else "secondary")
    if saved:
        if functional and outcome != "failed":
            st.warning("Select Issue found to document a functional problem.")
            return
        attachments = {}
        for index, upload in enumerate(uploads, 1):
            raw = upload.getvalue()
            if not reference_thumbnail(raw):
                st.warning(f"Choose a readable image for {upload.name}.")
                return
            label = f"Inspection photo {index} · {upload.name}"
            while label in labels:
                label = "New " + label
            attachments[label] = store.archive_photo(raw)
        try:
            employee = st.session_state.staff_account
            updated = store.record_check(case_id, selected, outcome, employee, finding, packet["revision"], labels,
                                         actor=employee, functional_issue=functional, attachments=attachments)
        except ReviewConflict as exc:
            st.warning(str(exc))
        else:
            st.session_state.entry_buffers.pop("finding_" + selected, None)
            st.session_state.setdefault("clear_entry_widgets", []).append(f"entry_{case_id}_finding_{selected}")
            recorded = next(c for c in updated["checks"] if c["id"] == selected)
            st.session_state[receipt_key] = {
                "revision": updated["revision"],
                "message": f"Finding saved · {check_status(recorded)} · {check_title(recorded)}",
            }
            st.rerun()

def show_manual_notes(packet, store):
    notes = packet.get("manual_notes", [])
    if notes:
        with st.expander(f"Additional inspection notes ({len(notes)})"):
            for entry in notes:
                st.caption(f"{entry['employee']} · {entry['at']}")
                if entry["note"]:
                    st.text(entry["note"])
                for photo in entry["photos"]:
                    if store:
                        _evidence_preview(store, photo["name"], photo["digest"])
                    else:
                        st.caption(photo["name"])


def additional_notes(store, case_id, packet):
    show_manual_notes(packet, store)
    with st.expander("Add a handover note (optional)"):
        note = buffered_text(case_id, "handover", "Anything else the next staff member needs to know?", multiline=True)
        save = st.button("Save handover note", key=f"save_handover_{case_id}")
        if save and note.strip():
            try:
                store.add_manual_note(case_id, note, [], st.session_state.staff_account, packet["revision"])
            except ReviewConflict as exc:
                st.warning(str(exc))
            else:
                st.session_state.entry_buffers.pop("handover", None)
                st.session_state.setdefault("clear_entry_widgets", []).append(f"entry_{case_id}_handover")
                st.rerun()
