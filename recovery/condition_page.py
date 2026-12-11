"""Photos, staff observations and physical checks."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os

import streamlit as st

from recovery import llm
from recovery.assessment_session import (
    _identity_on,
    _snapshot,
    _valuation_confirmed,
    _load_photos,
    _ordered_photos,
    _photo,
    go_to_step,
)
from recovery.catalog import Catalog
from recovery.handoff import ORIGINS, has_seller, item_origin
from recovery.valuation import fitting_issues, evidence_key, GRADES, GRADE_RULES, buyback_offer, grade_label, suggest_grade
from recovery.evidence import release_gaps
from recovery.evidence_ui import additional_notes, check_form, ownership_form
from recovery.ownership import assignments, local_checks, local_photos
from recovery.photo_jobs import photo_fingerprint, review_status, start_photo_job
from recovery.photo_review_ui import (
    draft_observations,
    finding_cards,
    finding_groups,
    observation_attachments,
    observation_inputs,
    photo_gallery,
    quality_feedback,
    release_check_indices,
    suggested_checks,
)
from recovery.presentation import _step_actions, zoom_image
from recovery.review import ReviewConflict, can_edit_condition, last_inspection
from recovery.review import inspection_hold as _inspection_hold
from recovery.schemas import normalize_defect


def _retain_review_entries():
    draft = st.session_state.pop("ai_draft", None)
    if draft and (draft.get("edits") or draft.get("staff_notes") or draft.get("decisions")):
        st.session_state.review_backup = draft


def _previous_entries():
    old = st.session_state.get("review_backup")
    if not old:
        return
    with st.expander("Your entries from the previous photo review"):
        st.caption("These entries refer to the earlier photos. Review the current images before confirming findings.")
        for key, decision in old.get("decisions", {}).items():
            values = old.get("edits", {}).get(key, [])
            st.text(" · ".join(str(v) for v in [decision, *values] if v))
        for entry in old.get("staff_notes", []):
            st.text(f"Staff observation · {entry['location']} · {entry['note']}")


def _restore_review_entries(draft, old):
    if not old:
        return
    current = draft["photo_digests"]
    for entry in old.get("staff_notes", []):
        entry = dict(entry)
        label = entry.get("photo_label")
        if label and old.get("photo_digests", {}).get(label) != current.get(label):
            entry["photo_label"] = ""
        draft.setdefault("staff_notes", []).append(entry)
    def signature(review, index):
        mark = review["report"]["defects"][index]
        owners = review["report"].get("proposed_owners", {}).get("defects", [])
        return (review.get("photo_digests", {}).get(mark["photo_label"]), mark["photo_label"],
                owners[index] if owners else "", mark["type"], mark["location"], mark.get("note"), mark.get("confidence"))
    lookup = {}
    for i in range(len(draft["report"]["defects"])):
        lookup.setdefault(signature(draft, i), []).append(i)
    prefix = f"finding_{old['key']}_"
    for key, decision in old.get("decisions", {}).items():
        if not key.startswith(prefix):
            continue
        signatures = [signature(old, int(i)) for i in key[len(prefix):].split("_")]
        if all(s[0] and len(lookup.get(s, [])) == 1 for s in signatures):
            members = "_".join(str(i) for i in sorted(lookup[s][0] for s in signatures))
            new_key = f"finding_{draft['key']}_{members}"
            draft.setdefault("decisions", {})[new_key] = decision
            if key in old.get("edits", {}):
                draft.setdefault("edits", {})[new_key] = old["edits"][key]


def _collect_photo_review(store, case, product, packet):
    case_id = case["case_id"]
    if st.session_state.step == 2 and case.get("received_at_desk") and "intake_photos" in case:
        before = st.session_state.photo_baseline
        current = {p["label"]: p["digest"] for p in _ordered_photos()}
        if current == before and case["intake_photos"] != before:
            st.session_state.photos = _load_photos(store.catalog_root, case, store)
            st.session_state.photo_baseline = dict(case["intake_photos"])
    active = st.session_state.setdefault("photo_jobs", {})
    active.pop(case_id, None)
    st.session_state.photo_review_stale = False
    if not product or not _identity_on():
        return
    revision = (packet or {}).get("revision", 0)
    fingerprint = photo_fingerprint(product["article_id"], _ordered_photos(), revision)
    job = store.photo_job(case_id, "review")
    if not job or job["fingerprint"] != fingerprint:
        last_review = (packet["assessments"][-1] if packet else {}).get("staff_review", {})
        st.session_state.photo_review_stale = bool(job and job["job_id"] != last_review.get("job_id"))
        existing = st.session_state.get("ai_draft", {})
        if not existing.get("legacy") or existing.get("fingerprint") != fingerprint:
            if existing.get("key") == last_review.get("job_id"):
                st.session_state.pop("ai_draft", None)
            else:
                _retain_review_entries()
        return
    if job["status"] == "running":
        active[case_id] = job
    elif job["status"] == "ready":
        existing = st.session_state.get("ai_draft", {})
        if existing.get("key") != job["job_id"]:
            meta = job["metadata"]
            report = dict(job["result"], model_photo_labels=meta["labels"])
            if all(name in meta for name in ("queued_at", "started_at", "finished_at")):
                report["timing"] = dict(queue_seconds=round(meta["started_at"]-meta["queued_at"], 1),
                                        inference_seconds=round(meta["finished_at"]-meta["started_at"], 1),
                                        attempt=meta["attempt"])
            _retain_review_entries()
            st.session_state.ai_draft = dict(
                photo_digests={p["label"]: p["digest"] for p in _ordered_photos()},
                fingerprint=fingerprint, revision=revision, intake=job["metadata"]["intake"],
                report=report, key=job["job_id"],
            )
            _restore_review_entries(st.session_state.ai_draft, st.session_state.get("review_backup"))


def _photo_guidance(store, case_id, product, photos):
    if os.getenv("RECOVERY_PHOTO_GUIDANCE_ENABLED") == "0" or not photos or not _identity_on() or not llm.photo_model_available():
        return
    fingerprint = photo_fingerprint(product["article_id"], photos)
    job = store.photo_job(case_id, "guidance", fingerprint)
    if job is None:
        recent = photos[-8:]
        start_photo_job(store, case_id, "guidance", fingerprint, {}, recent, product)
        job = store.photo_job(case_id, "guidance", fingerprint)
    if job and job["status"] == "ready":
        st.write(job["result"]["suggestion"])
    elif job and job["status"] == "running":
        review_status(store, case_id, "guidance", fingerprint)
    else:
        st.caption("Photo suggestions are unavailable. You can continue.")
        if st.button("Retry photo suggestion", key="photo_guidance_retry"):
            start_photo_job(store, case_id, "guidance", fingerprint, {},
                            photos[-8:], product, retry=True)
            st.rerun()


def _step_photos(catalog: Catalog, store, case, product: dict, order) -> None:
    packet = st.session_state.photo_evidence
    draft = st.session_state.get("ai_draft")
    photos = _ordered_photos()
    revision = (packet or {}).get("revision", 0)
    fingerprint = photo_fingerprint(product["article_id"], photos, revision)
    if draft and (draft["fingerprint"] != fingerprint or draft["revision"] != revision):
        _retain_review_entries()
        draft = None
    editable = can_edit_condition(order)
    result = last_inspection(order)
    if result and result["outcome"] == "passed" and order["status"] in ("draft", "reassessment"):
        st.header("Photos & condition")
        _valuation_form(store, catalog, case, product, photos, packet, inspection=result["evidence"])
        if _step_actions().button("Choose action", type="primary"):
            go_to_step(4)
        return
    if editable:
        _previous_entries()
    if not editable:
        draft = None
    if draft and st.session_state.get("closed_photo_review") != draft["key"]:
        if st.button("Back to photos", icon=":material/arrow_back:"):
            st.session_state.closed_photo_review = draft["key"]
            st.rerun()
        _review_photo_draft(store, case, product, photos, draft)
        if _step_actions().button("Check fittings"):
            go_to_step(3)
        return
    st.header("Photos & condition")
    held = bool(order and _inspection_hold(order))
    priority_checks = None
    if editable and not draft and (_identity_on() or held):
        gaps = release_gaps(product, packet)
        if gaps:
            st.write("1 condition check needs attention." if len(gaps) == 1 else f"{len(gaps)} condition checks need attention.")
            if st.button("Go to condition checks"):
                st.session_state.focus_check = gaps[0].get("id")
        if "focus_check" in st.session_state:
            st.session_state.checks_first = True
        if st.session_state.get("checks_first") or held:
            priority_checks = st.container()
    gallery_area = st.container()
    selection = f"condition_view_{case['case_id']}"
    siblings = [c for c in catalog.cases if case.get("intake_id") and c.get("intake_id") == case["intake_id"]
                and c["case_id"] != case["case_id"]]
    if editable:
        _photo_inputs(store, case, catalog, siblings, selection)
        photos = _ordered_photos()
    with st.container():
        if not _identity_on():
            st.caption("Match the product before starting condition checks.")
            if st.button("Go to product matching"):
                go_to_step(1)
        current_photos = {p["label"]: p["digest"] for p in photos}
        assessments = (packet or {}).get("assessments", [])
        changed_photos = bool(assessments) and current_photos != assessments[-1]["photos"]
        quality = next((a["photo_quality"] for a in reversed(assessments)
                        if a.get("photo_quality") and a["photos"] == current_photos), None)
        revision = (packet or {}).get("revision", 0)
        fingerprint = photo_fingerprint(product["article_id"], photos, revision)
        ready = bool(photos) and _identity_on() and llm.photo_model_available()
        draft = st.session_state.get("ai_draft")
        if draft and (draft["fingerprint"] != fingerprint or draft["revision"] != revision):
            _retain_review_entries()
            draft = None
        run_review = False
        if photos:
            with gallery_area:
                matched = case.get("intake_photos", {}).get("Item photo") if case.get("identity_confirmed") else None
                photo_gallery(photos, selection, matched)
        if quality:
            quality_feedback(quality)
        elif editable and not draft:
            _photo_guidance(store, case["case_id"], product, list(st.session_state.photos.values()))
        if st.session_state.photo_review_stale:
            st.caption("The previous review used different photos or checks. Run a new review to update it.")
        if editable and not draft and not st.session_state.get("photo_jobs", {}).get(case["case_id"]):
            job = store.photo_job(case["case_id"], "review", fingerprint)
            retry = job is not None and job["status"] == "failed"
            if retry:
                st.warning(f"Photo review could not finish. {job['error']}")
            run_review = st.button("Retry AI photo review" if retry else "Run AI photo review",
                                   type="secondary" if packet and not changed_photos else "primary", disabled=not ready)
            if not photos:
                st.caption("Add a photo to run the review.")
            elif not llm.photo_model_available():
                st.caption("AI review is unavailable. You can add your own observation below.")
        if run_review:
            intake = case.get("intake") or ""
            if case.get("seller_claims"):
                intake += " Unverified seller statement: " + " ".join(case["seller_claims"])
            if case.get("question"):
                intake += " " + case["question"]
            staff_defects = [normalize_defect(d) for d in st.session_state.defects if d.get("source") != "vision"]
            if staff_defects or case.get("reported_missing") or st.session_state.functional_notes:
                intake += " " + json.dumps({"reported_defects": staff_defects,
                                            "reported_missing": case.get("reported_missing", []),
                                            "functional_notes": st.session_state.functional_notes})
            context = {}
            model_photos = photos
            if siblings:
                context["component_context"] = dict(current=case["case_id"], article=case["article_id"],
                    siblings={c["case_id"]: c["article_id"] for c in siblings})
            if packet and assignments(packet):
                intake += " Employee-confirmed scope: " + packet["ownership"]["note"]
                previous = packet["assessments"][-1]["photos"]
                model_photos = [p for p in photos if p["label"] in local_photos(packet)
                                or p["digest"] != previous.get(p["label"])]
            if not model_photos:
                st.info("Add a photo of this item to continue.")
                return
            parts = catalog.parts_for(product["article_id"])
            start_photo_job(
                store, case["case_id"], "review", fingerprint,
                {"intake": intake.strip(), "labels": [p["label"] for p in model_photos]},
                model_photos, product, parts=parts, intake=intake.strip(), existing_checks=local_checks(packet),
                independent=True, retry=retry, **context,
            )
            st.rerun()
        if draft:
            if st.button("Review photo findings", type="primary"):
                st.session_state.pop("closed_photo_review", None)
                st.rerun()
        elif packet or st.session_state.defects:
            findings = st.session_state.defects
            groups = finding_groups(findings)
            count = len(groups)
            with st.expander(f"View saved findings · {count}"):
                for indices in groups:
                    finding = findings[indices[0]]
                    st.write(f"{finding['location']} · {finding.get('note') or finding['type']}")
                    st.caption(" · ".join(dict.fromkeys(findings[i]["photo_label"] for i in indices if findings[i].get("photo_label"))))
                    for i in indices:
                        for label, digest in findings[i].get("supporting_photos", {}).items():
                            if raw := store.archived_photo(digest):
                                zoom_image(raw, label, width=144)
            if editable and packet and not changed_photos:
                ownership_form(store, catalog, case, packet, "photos")
            elif changed_photos:
                st.caption("The saved review covers an earlier set of photos.")
    if not draft and (_identity_on() or held) and editable:
        panel = priority_checks if priority_checks is not None else st.container()
        with panel.expander("Staff observations & checks", expanded=priority_checks is not None):
            if priority_checks is None and not held:
                _add_defect(store, case, photos, packet)
            if not st.session_state.get("photo_jobs", {}).get(case["case_id"]):
                _condition_checks(store, case, product, photos, packet)
            if priority_checks is not None and not held:
                with st.expander("Add a staff observation"):
                    _add_defect(store, case, photos, packet)
        if not held and not st.session_state.get("photo_jobs", {}).get(case["case_id"]):
            _valuation_form(store, catalog, case, product, photos, packet)
    if held:
        if _step_actions().button("Return to work order", type="primary"):
            go_to_step(5)
        return
    if _step_actions().button("Check fittings", type="secondary" if ready and not packet else "primary"):
        go_to_step(3)


def _photo_inputs(store, case, catalog, siblings, selection):
    first_upload = not (st.session_state.photos or st.session_state.get("checks_first") or st.session_state.get("photo_evidence"))
    with st.expander("Add photos", expanded=st.session_state.pop("open_photo_upload", False) or first_upload):
        if siblings and st.button("Include photos from this delivery"):
            current = st.session_state.photos
            known = {p["digest"] for p in current.values()}
            for sibling in siblings:
                saved = store.photo_evidence(sibling["case_id"])
                if saved:
                    candidates = [(label, store.archived_photo(digest)) for label, digest in local_photos(saved).items()]
                else:
                    candidates = [(label, p["bytes"]) for label, p in _load_photos(catalog.root, sibling, store).items()]
                for label, raw in candidates:
                    if raw is None:
                        continue
                    digest = hashlib.sha256(raw).hexdigest()
                    if digest in known:
                        continue
                    if label in current:
                        label = f"{sibling['case_id']} · {label} [{digest[:12]}]"
                    current[label] = _photo(label, label, raw)
                    known.add(digest)
            st.caption(f"{len(current)} unique photos available to link to items.")
        capture = st.radio("Photo source", ["Choose from album", "Take a photo"], horizontal=True,
                           label_visibility="collapsed", key=f"photo_mode_{st.session_state.epoch}")
        if capture == "Take a photo":
            sequence = st.session_state.get("capture_sequence", 0)
            camera = st.camera_input("Take an item or damage photo", key=f"capture_{st.session_state.epoch}_{sequence}")
            if camera is not None:
                raw = camera.getvalue()
                while f"Camera photo {sequence + 1}" in st.session_state.photos:
                    sequence += 1
                label = f"Camera photo {sequence + 1}"
                st.session_state.photos[label] = _photo(label, camera.name, raw)
                _save_photo_changes(store, case)
                st.session_state.capture_sequence = sequence + 1
                st.rerun()
        else:
            key = f"album_{st.session_state.epoch}"
            if key not in st.session_state:
                st.session_state.album_batch = {}
            st.file_uploader("Choose item or damage photos", type=["png", "jpg", "jpeg", "webp"],
                             accept_multiple_files=True, key=key, on_change=_album_changed, args=(key,))
        current_view = st.session_state.get(selection)
        in_upload_list = capture == "Choose from album" and current_view in st.session_state.get("album_batch", {}).values()
        if current_view in st.session_state.photos and not in_upload_list and current_view != "Item photo":
            if st.button(f"Remove {current_view}"):
                del st.session_state.photos[current_view]
        _save_photo_changes(store, case)


def _open_staff_checklist(store, case, product, photos, revision):
    try:
        store.start_staff_checks(case["case_id"], product["article_id"],
                                 {p["label"]: store.archive_photo(p["bytes"]) for p in photos},
                                 revision, case.get("intake", ""))
    except ReviewConflict as exc:
        st.warning(str(exc))
    else:
        st.session_state.pop("ai_draft", None)
        st.rerun()


def _save_photo_changes(store, case):
    if not case.get("received_at_desk"):
        return
    photos = st.session_state.photos
    after = {label: p["digest"] for label, p in photos.items()}
    before = st.session_state.photo_baseline
    if after == before:
        return
    for label, digest in after.items():
        if before.get(label) != digest:
            store.archive_photo(photos[label]["bytes"])
    try:
        merged, renamed = store.update_intake_photos(case["case_id"], before, after)
    except ReviewConflict as exc:
        st.error(str(exc))
        if st.button("Load current photos and keep my other entries"):
            latest = store.component(case["case_id"])
            st.session_state.photos = _load_photos(store.catalog_root, latest, store)
            st.session_state.photo_baseline = latest["intake_photos"]
            st.session_state.album_batch = {}
            st.rerun()
        st.stop()
    st.session_state.photo_baseline = merged
    if merged != after:
        st.session_state.photos = _load_photos(store.catalog_root, {"intake_photos": merged}, store)
        batch = st.session_state.get("album_batch", {})
        st.session_state.album_batch = {k: renamed.get(v, v) for k, v in batch.items()}
        st.toast("Photos from both windows are available.")


def _album_changed(key):
    photos = st.session_state.photos
    batch = st.session_state.get("album_batch", {})
    uploads = st.session_state[key] or []
    by_digest = {p["digest"]: label for label, p in photos.items()}
    owned = set(batch.values())
    labels = {}
    index = 1
    for upload in uploads:
        raw = upload.getvalue()
        digest = hashlib.sha256(raw).hexdigest()
        label = by_digest.get(digest)
        if label is None:
            while f"Album photo {index}" in photos:
                index += 1
            label = f"Album photo {index}"
            photos[label] = _photo(label, upload.name, raw)
            by_digest[digest] = label
            owned.add(label)
        if label in owned:
            labels[upload.file_id] = label
    for removed in set(batch.values()) - set(labels.values()):
        photos.pop(removed, None)
    st.session_state.album_batch = labels


def _review_photo_draft(store, case, product, photos, draft):
    report = draft["report"]
    prior = [d for d in st.session_state.defects if d.get("source") != "vision"]
    accepted, count, pending = finding_cards(draft, photos, prior)
    if timing := report.get("timing"):
        with st.expander("Review timing"):
            st.caption(f"Queued {timing['queue_seconds']} s · Analysis {timing['inference_seconds']} s · Attempt {timing['attempt']}")
    quality = report.get("photo_quality")
    if isinstance(quality, dict) and quality["status"] != "sufficient":
        if st.button("Retake or add photos"):
            st.session_state.closed_photo_review = draft["key"]
            st.session_state.open_photo_upload = True
            st.rerun()
        if quality["status"] == "unassessable":
            if st.button("Continue with physical inspection"):
                _open_staff_checklist(store, case, product, photos, draft["revision"])
            return
    checks = release_check_indices(report, product)
    promoted, advisory = suggested_checks(draft, product, checks, accepted)
    checks = sorted([*checks, *promoted])
    staff_notes = draft_observations(draft, photos, store)
    count += len(staff_notes)
    label = f"Save {count} finding" + ("" if count == 1 else "s")
    if pending:
        st.caption("Review the remaining finding before saving." if pending == 1 else f"Review {pending} remaining findings before saving.")
    if st.button(label, type="primary", key="save_photo_findings", disabled=bool(pending)):
        if any(not defect["location"] for _, defect in accepted):
            st.warning("Add a location for each included observation.")
            return
        reviewed = dict(report, defects=[d for _, d in accepted],
                        checks=[{k: v for k, v in report["checks"][i].items() if k != "finding_indices"} for i in checks],
                        advisory_checks=[report["checks"][i] for i in advisory],
                        summary=f"Staff saved {count} photo finding{'s' if count != 1 else ''}.",
                        staff_review=dict(job_id=draft["key"], reviewed_by=st.session_state.staff_account,
                                          original=report["defects"], included=[i for i, _ in accepted],
                                          original_summary=report["summary"], proposed_checks=report["checks"],
                                          included_checks=checks, promoted_checks=promoted, advisory_checks=advisory))
        if owners := report.get("proposed_owners"):
            reviewed["proposed_owners"] = dict(owners, defects=[owners["defects"][i] for i, _ in accepted],
                                               checks=[owners["checks"][i] for i in checks])
        try:
            store.save_photo_assessment(case["case_id"], product["article_id"], draft["intake"],
                                        {p["label"]: store.archive_photo(p["bytes"]) for p in photos},
                                        reviewed, draft["revision"], staff_notes=staff_notes,
                                        employee=st.session_state.staff_account)
        except ReviewConflict as exc:
            st.warning(str(exc))
        else:
            del st.session_state.ai_draft
            st.session_state.pop("review_backup", None)
            st.rerun()


def _add_defect(store, case, photos, packet) -> None:
    form_id = int(st.session_state.get("defect_form") or 0)
    buffer = st.session_state.get("observation_buffer") or {}
    key = f"observation_{case['case_id']}_{form_id}"
    defect, selected, uploads = observation_inputs(photos, key, buffer)
    previous_files = dict(buffer.get("files", {}))
    try:
        files = observation_attachments(store, [], [], uploads)
    except ValueError as exc:
        st.warning(str(exc))
        files = {}
        invalid = True
    else:
        invalid = False
    previous_files.update(files)
    if previous_files:
        keep = st.multiselect("Supporting files to keep", list(previous_files), default=list(previous_files),
                              key=key + "_keep_" + hashlib.sha256(str(sorted(previous_files)).encode()).hexdigest()[:12])
        previous_files = {name: previous_files[name] for name in keep}
    st.session_state.observation_buffer = dict(type=defect["type"], location=defect["location"], note=defect["note"],
                                              photos=selected, files=previous_files)
    save = st.button("Save observation", key=key + "_save", disabled=invalid)
    if save:
        if not defect["location"]:
            st.warning("Add a location, for example top panel.")
            return
        try:
            defect["supporting_photos"] = {**observation_attachments(store, photos, selected, []), **previous_files}
        except ValueError as exc:
            st.warning(str(exc))
            return
        observer = st.session_state.staff_account
        try:
            digests = {p["label"]: store.archive_photo(p["bytes"]) for p in photos}
            if packet and digests != packet["assessments"][-1]["photos"]:
                defect["note"] = defect["note"] or defect["type"].replace("_", " ").capitalize()
                store.save_photo_assessment(case["case_id"], case["article_id"], case.get("intake", ""), digests,
                    dict(release_version=2, summary="Staff observation added.", origin="staff_observation",
                         defects=[], checks=[]), packet["revision"], staff_notes=[defect], employee=observer)
            else:
                store.add_component_defect(case["case_id"], case["article_id"], digests, defect, observer,
                                           (packet or {}).get("revision", 0))
        except ReviewConflict as exc:
            st.warning(str(exc))
            return
        st.session_state.observation_buffer = {}
        st.session_state.defect_form = form_id + 1
        st.rerun()


def _condition_checks(store, case, product, photos, packet):
    if not packet or packet["assessments"][-1]["photos"] != {p["label"]: p["digest"] for p in photos}:
        if st.button("Open condition checklist"):
            _open_staff_checklist(store, case, product, photos, (packet or {}).get("revision", 0))
        return
    if any("requirement" in gap and "id" not in gap for gap in release_gaps(product, packet)):
        if st.button("Update checks for current item"):
            _open_staff_checklist(store, case, product, photos, packet["revision"])
    check_form(store, case["case_id"], packet, "manual")
    additional_notes(store, case["case_id"], packet)


def _valuation_form(store, catalog, case, product, photos, packet, *, inspection=None):
    assumptions = catalog.assumptions
    currency = product.get("currency") or "CHF"
    snapshot = inspection or _snapshot(case, product)
    defects = snapshot["defects"]
    notes = snapshot["functional_notes"]
    basis = evidence_key(product["article_id"], defects, notes, packet, snapshot["photos"],
                         snapshot.get("missing_qty"), snapshot.get("damaged_qty"))
    suggested, reasons, unsure = suggest_grade(defects, notes, product, assumptions)
    saved = st.session_state.get("valuation") or {}
    confirmed = saved if saved.get("findings") == basis else None
    receipt = case.get("refund_receipt") or saved.get("refund_issued")
    recount = st.session_state.pop("fitting_recheck", None) == case["case_id"]
    with st.container(key="valuation_form", border=True):
        if receipt:
            amount = receipt.get("amount", saved.get("offer"))
            if amount is not None:
                st.caption(f"Previously issued · {currency} {amount:,.2f} · {receipt['by']} · {receipt['at'][:10]}")
        if item_origin(case) is None:
            st.subheader("Confirm item source")
            origin = st.radio("Original intake", list(ORIGINS), index=None, format_func=ORIGINS.get,
                              key="legacy_source_" + case["case_id"])
            if st.button("Save item source", disabled=not origin):
                try:
                    store.confirm_origin(case["case_id"], origin, st.session_state.staff_account)
                except ReviewConflict as exc:
                    st.warning(str(exc))
                else:
                    st.rerun()
            return
        seller = has_seller(case)
        st.subheader("Condition grade and buyback offer" if seller else "Condition grade")
        gaps = release_gaps(product, packet)
        issues = fitting_issues(snapshot.get("missing_qty", {}), snapshot.get("damaged_qty", {}))
        if (packet or {}).get("fitting_issues", {}) != issues:
            st.warning("Confirm the revised count in Check fittings before grading.")
            return
        if (gaps or snapshot.get("pending_inspection") or not snapshot["identity_confirmed"]
                or packet["assessments"][-1]["photos"] != snapshot["photos"]):
            if recount:
                st.warning("The fittings count changed. Review the outstanding checks before confirming the grade.")
            else:
                st.info("Complete the physical checks for the current photos before confirming the grade.")
            return

        st.markdown("**1 · Condition grade**")
        if saved.get("grade") and not confirmed:
            st.warning("The evidence changed. Confirm the grade again.")
        if issues:
            st.info("Fittings to replace · " + " · ".join(
                f"{part} — {m} missing, {d} damaged" for part, (m, d) in issues.items()))
            st.caption(f"Suggested grade excluding fittings · {grade_label(assumptions, suggested)}. "
                       "Consider the replacement list before confirming.")
        else:
            st.info(f"Suggested from the findings: **{grade_label(assumptions, suggested)}** · {' '.join(reasons)}")
        if unsure:
            st.caption("At least one AI finding is uncertain. Check it on the item before you confirm.")
        epoch = st.session_state.epoch
        grade_key = f"grade_{epoch}_{case['case_id']}"
        auto_key = grade_key + "_suggested"
        current_pick = st.session_state.get(grade_key)
        if current_pick not in GRADES:
            st.session_state[grade_key] = saved["grade"] if confirmed else suggested
        elif not confirmed and current_pick == st.session_state.get(auto_key):
            # Follow the suggestion until staff pick a grade themselves.
            st.session_state[grade_key] = suggested
        st.session_state[auto_key] = suggested
        grade = st.radio("Condition grade", GRADES, key=grade_key, format_func=lambda g: grade_label(assumptions, g),
                         captions=[GRADE_RULES[g] for g in GRADES], label_visibility="collapsed")
        if grade != suggested:
            st.caption(f"You chose a different grade from the suggestion ({grade_label(assumptions, suggested)}).")

        reference = None
        outside = False
        reason = ""
        if receipt:
            offer = receipt.get("amount", saved.get("offer"))
            reason = saved.get("offer_reason", "")
        elif seller:
            st.markdown("**2 · Buyback offer to the customer**")
            reference = buyback_offer(product, assumptions, grade)
            if grade == "not_resellable":
                st.caption("Items that cannot be resold get no buyback payment. Enter an amount only for an exception, with a reason.")
                low = high = default = 0.0
            elif reference is None:
                st.caption("This product has no retail price on record, so there is no reference offer. Enter the offer and a reason.")
                low = high = default = None
            else:
                low, high, default = reference["low"], reference["high"], reference["reference"]
                st.caption(f"Reference {currency} {default:,.2f} · {reference['rate']:.0%} of the {currency} "
                           f"{reference['retail']:,.2f} retail price. Any offer from {currency} {low:,.2f} to "
                           f"{currency} {high:,.2f} needs no reason.")
            offer_key = f"offer_{epoch}_{case['case_id']}_{grade}"
            if offer_key not in st.session_state:
                keep = confirmed and saved.get("grade") == grade and saved.get("offer") is not None
                st.session_state[offer_key] = float(saved["offer"]) if keep else default
            offer = st.number_input(f"Buyback offer ({currency})", min_value=0.0, step=0.5, key=offer_key)
            outside = offer is None or low is None or not (low - 0.005 <= offer <= high + 0.005)
            reason = ""
            if outside and offer is not None:
                reason = st.text_input("Reason for this offer", key=f"offer_reason_{epoch}_{case['case_id']}",
                                       value=saved.get("offer_reason", ""),
                                       placeholder="Example: complete set in high demand at this store").strip()
                st.caption("This offer is outside the reference range, so a reason is required.")

        else:
            offer = 0.0

        current = dict(grade=grade, offer=None if offer is None else round(float(offer), 2), offer_reason=reason)
        if confirmed and all(confirmed.get(k) == v for k, v in current.items()):
            summary = f"Confirmed · {grade_label(assumptions, grade)}"
            if seller:
                summary += f" · buyback offer {currency} {current['offer']:,.2f}"
            st.success(summary)
            if has_seller(case):
                _seller_receipt(store, case, product, assumptions, confirmed, snapshot)
            return
        if st.button("Confirm grade and offer" if seller else "Confirm grade", type="primary", key="confirm_valuation"):
            if offer is None:
                st.error("Enter the buyback offer first.")
            elif outside and not reason:
                st.error("Add a reason for an offer outside the reference range.")
            elif saved.get("refund_issued") and saved.get("offer") != current["offer"]:
                st.error(f"The refund card was already issued for {currency} {saved['offer']:,.2f}. Keep that offer.")
            else:
                valuation = dict(
                    current, suggested_grade=suggested, findings=basis,
                    refund_issued=receipt,
                    confirmed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    reference=None if reference is None or grade == "not_resellable" else reference["reference"],
                    confirmed_by=st.session_state.get("staff_account", ""))
                if case.get("received_at_desk"):
                    try:
                        valuation = store.confirm_valuation(snapshot, valuation, case.get("confirmed_valuation"))
                    except ReviewConflict as exc:
                        st.warning(str(exc))
                        return
                st.session_state.valuation = valuation
                st.rerun()


def _seller_receipt(store, case, product, assumptions, valuation, snapshot):
    """What the customer who brought the item in receives, and whether they have been paid."""
    currency = product.get("currency") or "CHF"
    saved = st.session_state.get("valuation") or {}
    with st.container(key="seller_receipt", border=True):
        st.markdown("**Seller receipt**")
        st.caption("Show this to the customer who brought the item in.")
        st.write(f"{product['name']} · article {product['article_id']} · item {case['case_id']}")
        st.write(f"Condition · {grade_label(assumptions, valuation['grade'])}")
        line = f"Buyback offer · {currency} {valuation['offer']:,.2f}, paid as an IKEA refund card"
        st.write(line + (f" · {valuation['offer_reason']}" if valuation.get("offer_reason") else ""))
        stamp = str(saved.get("confirmed_at") or "")[:16].replace("T", " ")
        st.caption(f"Assessed by {valuation.get('confirmed_by') or 'staff'}" + (f" · {stamp} UTC" if stamp else ""))
        refund = saved.get("refund_issued")
        if refund:
            st.success(f"Refund card issued · {refund['at'][:16].replace('T', ' ')} UTC · {refund['by']}")
        elif not case.get("received_at_desk") or case.get("registered_by") not in (None, st.session_state.staff_account):
            st.caption("Payment is recorded by the registering employee on the physical intake.")
        elif valuation["offer"] <= 0:
            st.caption("No payment is due for this item.")
        else:
            st.caption("Payment · refund card not issued yet")
            if st.button("Refund card issued", key="refund_issued"):
                try:
                    refund = store.record_refund(snapshot, saved, st.session_state.staff_account)
                except ReviewConflict as exc:
                    st.warning(str(exc))
                else:
                    st.session_state.valuation = dict(saved, refund_issued=refund)
                    st.rerun()
