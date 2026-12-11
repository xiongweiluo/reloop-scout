"""Restore, snapshot and persist the active staff assessment."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import streamlit as st

from recovery.catalog import Catalog
from recovery.valuation import GRADES, evidence_key
from recovery.ownership import local_defects
from recovery.photo_jobs import photo_fingerprint
from recovery.presentation import entry_widget_key
from recovery.receiving import open_workspace
from recovery.working_copy import WorkingCopyConflict
from recovery.review import ReviewConflict
from recovery.review import inspection_hold as _inspection_hold
from recovery.review import last_inspection
from recovery.review import order_state as _order_state
from recovery.review import reopened_draft
from recovery.schemas import normalize_defect
from recovery.workflow import assessment_prerequisite, restored_step

OVERVIEW_SLOTS = ("Front", "Back", "Left side", "Right side")


def go_to_step(step):
    st.session_state.step = restored_step(step)
    st.rerun()


def _desk_order(store, case_id, step):
    if step == 5:
        selected = st.session_state.get(f"open_saved_order_{case_id}") or st.session_state.get(f"queue_ticket_{case_id}")
        if selected:
            order = store.get(selected)
            if order and order["case_id"] == case_id:
                return order
    order = store.open_for_case(case_id)
    if not order and step == 0:
        latest = store.latest_for_case(case_id)
        if latest and latest["status"] in ("closed", "cancelled"):
            return latest
    return order


def _load_assessment(order, case, catalog, store):
    if not order:
        return
    # A new assessment after a terminal order needs its own physical count.
    archived = order["status"] in ("closed", "cancelled")
    if archived:
        cycle = (order["ticket_id"], order["revision"])
        saved = False
    elif order["status"] == "draft" and not last_inspection(order):
        reopened = reopened_draft(order)
        if not reopened and not order["review"]:
            return
        revision, saved = reopened or (None, True)
        cycle = (order["ticket_id"], revision)
    else:
        return
    if st.session_state.get("assessment_cycle") == cycle:
        return
    if archived and store.open_for_case(case["case_id"]):
        return  # Viewing historical details must preserve the active assessment.
    st.session_state.assessment_cycle = cycle
    inspection = (order["review"] or {}).get("inspection", {})
    article = case["article_id"]
    matched = _identity_on() if archived else (
        inspection.get("article_id") == article and inspection.get("identity_confirmed", False)
    )
    st.session_state.epoch += 1
    st.session_state[f"ident_{st.session_state.epoch}"] = matched
    st.session_state[f"check_saved_{st.session_state.epoch}"] = saved and inspection.get("checklist_confirmed", False)
    # Start each reopened order with a fresh count until its new draft is saved.
    counts = inspection if saved else {}
    st.session_state[_qty_key(article)] = [
        _fitting_count_row(part, counts.get("missing_qty", {}).get(part["part_id"], 0),
                           counts.get("damaged_qty", {}).get(part["part_id"], 0))
        for part in catalog.parts_for(article)
    ]
    st.session_state.selected_route = order["route_id"] if saved else None
    st.session_state.functional_notes = counts.get("functional_notes", "")
    if saved:
        st.session_state.current_credit = inspection.get("buyback_credit")
        st.session_state.sale_prices[article] = inspection.get("sale_price")
        st.session_state.defects = [normalize_defect(d) for d in inspection["defects"]]
        restored = dict(inspection.get("valuation") or {})
        st.session_state.valuation = restored
        if not inspection.get("photo_evidence") and "intake_photos" not in case:
            photos = {}
            for label, digest in inspection.get("photos", {}).items():
                original = st.session_state.photos.get(label)
                if original and original["digest"] == digest:
                    photos[label] = original
                elif (raw := store.archived_photo(digest)) is not None:
                    photos[label] = _photo(label, label, raw)
            st.session_state.photos = photos


def _restore_evidence(store, case, packet):
    # Restore persisted observations when a new browser session opens the case.
    if packet and st.session_state.get("loaded_photo_revision") != packet["revision"]:
        source = packet["assessments"][-1]
        restore_assessment = st.session_state.loaded_photo_revision is None and "intake_photos" not in case
        if restore_assessment:
            st.session_state.photos = {}
        if restore_assessment or source.get("origin") == "staff_assignment":
            for label, digest in source["photos"].items():
                raw = store.archived_photo(digest)
                if raw is not None:
                    st.session_state.photos[label] = _photo(label, f"{label} · saved assessment", raw)
        if restore_assessment:
            st.session_state.photo_baseline = dict(source["photos"])
        kept = [d for d in st.session_state.defects if d.get("source") != "vision" and not d.get("evidence_ref")]
        st.session_state.defects = kept + local_defects(packet)
        st.session_state.loaded_photo_revision = packet["revision"]
    unresolved = store.unresolved_hold(case["case_id"])
    st.session_state.pending_inspection = unresolved is not None
    for defect in unresolved or []:
        if defect not in [normalize_defect(d) for d in st.session_state.defects]:
            st.session_state.defects.append(defect)
    st.session_state.photo_evidence = packet


def _case_status(order):
    tone = "neutral"
    if order:
        status = _order_state(order)
        if order["status"] == "cancelled" and st.session_state.pending_inspection:
            tone = "pending"
            status = "Work order cancelled · item on hold"
        elif _inspection_hold(order):
            result = last_inspection(order)
            tone = "failed" if result and result["outcome"] == "failed" else "pending"
        elif order["status"] in ("approved", "closed"):
            tone = "verified"
    elif st.session_state.pending_inspection:
        tone = "pending"
        status = "On hold · inspection"
    elif _identity_on():
        tone = "verified"
        status = "Product matched"
    else:
        tone = "pending"
        status = "Product match pending"
    return status, tone


def _apply_pending_case(catalog: Catalog, store) -> None:
    pending = st.session_state.pop("pending_case", None)
    if not pending:
        return
    if pending != st.session_state.loaded_case:
        _reset(catalog.case(pending), catalog, store)
    st.session_state.step = restored_step(st.session_state.pop("pending_case_step", 1))
    if st.session_state.pop("pending_checks_first", False):
        st.session_state.checks_first = True
    if label := st.session_state.pop("pending_label_number", None):
        st.session_state[f"scan_{st.session_state.epoch}"] = label
    if st.session_state.pop("pending_identity", False):
        st.session_state[f"scan_{st.session_state.epoch}"] = st.session_state.article_id
        st.session_state[f"ident_{st.session_state.epoch}"] = True


def _fitting_count_row(part, missing, damaged):
    return {
        "Part": part["name"] + ("" if part.get("visible_in_photo") else " (hidden)"),
        "Number": str(part["part_id"]),
        "Expected": int(part.get("expected_qty") or 0),
        "Missing": int(missing or 0),
        "Damaged": int(damaged or 0),
    }


def _ticket_blocker(route: dict | None) -> tuple[int, str, str] | None:
    prerequisite = assessment_prerequisite(
        matched=_identity_on(), counted=_checklist_on(), draft=st.session_state.get("ai_draft"),
        running=st.session_state.loaded_case in st.session_state.get("photo_jobs", {}))
    if prerequisite:
        return prerequisite
    if route is None or not route["eligible"]:
        reason = "Choose an action for this item first." if route is None else route["reason"]
        return 4, reason, "Go to action selection"
    return None


def _evaluation(catalog, store, case, product) -> dict:
    return store.evaluate(_snapshot(case, product), catalog)


def _snapshot(case, product) -> dict:
    missing, damaged = _quantities(case, product["article_id"])
    packet = st.session_state.photo_evidence
    photos = {label: photo["digest"] for label, photo in st.session_state.photos.items()}
    return {
        "case_id": case["case_id"],
        "channel": case.get("channel"),
        **{k: case[k] for k in ("intake_id", "component_id", "seller_claims", "seller_source", "origin") if k in case},
        **({"employee": case["employee"]} if case.get("employee") else {}),
        "article_id": product["article_id"],
        "identity_confirmed": _identity_on(),
        "checklist_confirmed": _checklist_on(),
        "defects": [normalize_defect(d) for d in st.session_state.defects],
        "functional_notes": st.session_state.functional_notes,
        "missing_qty": missing,
        "damaged_qty": damaged,
        "sale_price": _sale_price(product),
        "buyback_credit": st.session_state.get("current_credit", case.get("buyback_credit")),
        "condition_summary": _condition_summary(case, product),
        **({"valuation": valuation} if (valuation := _valuation_confirmed()) else {}),
        "photos": photos,
        **({"pending_inspection": True} if st.session_state.pending_inspection else {}),
        **({"photo_evidence": packet} if packet else {}),
    }


def _condition_summary(case: dict, product: dict) -> str:
    bits = []
    for defect in st.session_state.defects:
        line = f"{defect.get('type', 'mark')} on {defect.get('location', 'unspecified')} ({defect.get('source', 'staff')})"
        if str(defect.get("note") or "").strip():
            line += f": {defect['note'].strip()}"
        bits.append(line)
    missing, damaged = _quantities(case, product["article_id"])
    count_status = "staff confirmed" if _checklist_on() else "awaiting count"
    for part_id, qty in missing.items():
        if qty:
            bits.append(f"{qty} missing {part_id}, {count_status}")
    for part_id, qty in damaged.items():
        if qty:
            bits.append(f"{qty} damaged {part_id}, {count_status}")
    notes = st.session_state.functional_notes
    if notes.strip():
        bits.append(notes.strip())
    if st.session_state.photos:
        bits.append(f"{len(st.session_state.photos)} photo(s) attached")
    return "; ".join(bits) if bits else "No condition notes."


def _quantities(case: dict, article_id: str) -> tuple[dict[str, int], dict[str, int]]:
    saved = st.session_state.get(_qty_key(article_id))
    if saved:
        missing, damaged = {}, {}
        for row in saved:
            missing[str(row["Number"])] = max(0, int(row["Missing"] or 0))
            damaged[str(row["Number"])] = max(0, int(row["Damaged"] or 0))
        return missing, damaged
    missing = {}
    if article_id == case.get("article_id"):
        for row in case.get("reported_missing") or []:
            missing[row["part_id"]] = int(row["qty"])
    return missing, {}


def _sale_price(product: dict) -> float | None:
    default = (product.get("pricing") or {}).get("prepared_resale_price")
    return st.session_state.sale_prices.get(product["article_id"], default)


def _qty_key(article_id: str) -> str:
    return f"qty_{st.session_state.epoch}_{article_id}"


def _identity_on() -> bool:
    return bool(st.session_state.get(f"ident_{st.session_state.epoch}"))


def _checklist_on() -> bool:
    return bool(st.session_state.get(f"check_saved_{st.session_state.epoch}"))


def _step_name() -> str:
    return ["case", "identity", "evidence", "parts", "decision", "ticket"][st.session_state.step]


def _ensure_session() -> None:
    st.session_state.setdefault("loaded_case", None)
    st.session_state.setdefault("epoch", 0)
    st.session_state.setdefault("step", 0)
    st.session_state.setdefault("article_id", "")
    st.session_state.setdefault("defects", [])
    st.session_state.setdefault("photos", {})
    st.session_state.setdefault("messages", [])
    st.session_state.setdefault("selected_route", None)
    st.session_state.setdefault("flash", "")
    st.session_state.setdefault("identity_error", "")
    st.session_state.setdefault("valuation", {})


def _reset(case: dict, catalog: Catalog, store) -> None:
    st.session_state.pop("merge_refresh", None)
    st.session_state.pop("review_backup", None)
    st.session_state.observation_buffer = {}
    st.session_state.entry_buffers = {}
    st.session_state.pop("focus_check", None)
    st.session_state.pop("checks_first", None)
    st.session_state.pop("assessment_cycle", None)
    st.session_state.pop("ai_draft", None)
    st.session_state.loaded_case = case["case_id"]
    st.session_state.epoch = int(st.session_state.epoch) + 1
    st.session_state.step = 0
    st.session_state.reported_missing = case.get("reported_missing", [])
    st.session_state.current_credit = case.get("buyback_credit")
    st.session_state.sale_prices = {}
    st.session_state.valuation = {}
    st.session_state.functional_notes = case.get("functional_notes") or ""
    st.session_state.article_id = case["article_id"]
    st.session_state.defects = [normalize_defect(item) for item in case.get("declared_defects") or []]
    st.session_state.photos = _load_photos(catalog.root, case, store)
    if case.get("identity_confirmed"):
        st.session_state[f"ident_{st.session_state.epoch}"] = True
    st.session_state.photo_baseline = {k: v["digest"] for k, v in st.session_state.photos.items()}
    st.session_state.capture_sequence = 0
    st.session_state.messages = []
    st.session_state.loaded_photo_revision = None
    st.session_state.selected_route = None
    st.session_state.flash = ""
    st.session_state.identity_error = ""
    st.session_state.defect_form = 0

    progress = case.get("progress", {}) if case.get("registered_by") == st.session_state.staff_account else {}
    st.session_state.work_baseline = json.loads(json.dumps(progress))
    if progress:
        st.session_state[f"ident_{st.session_state.epoch}"] = progress.get("matched", case.get("identity_confirmed", False))
        st.session_state[f"check_saved_{st.session_state.epoch}"] = progress.get("confirmed", False)
        st.session_state[_qty_key(case["article_id"])] = progress.get("counts", [])
        st.session_state.functional_notes = progress.get("notes", st.session_state.functional_notes)
        st.session_state.current_credit = progress.get("credit", case.get("buyback_credit"))
        st.session_state.sale_prices = progress.get("prices", {})
        st.session_state.selected_route = progress.get("route", None)
        st.session_state.valuation = progress.get("valuation") or {}
        if progress.get("cycle"):
            st.session_state.assessment_cycle = tuple(progress["cycle"])
        st.session_state.review_backup = progress.get("review_backup")
        st.session_state.observation_buffer = progress.get("observation_buffer", {})
        st.session_state.entry_buffers = progress.get("entry_buffers", {})
        if draft := progress.get("ai_draft"):
            if isinstance(draft["fingerprint"], (list, tuple)):
                _, recorded = draft["fingerprint"]
                photos = [{"label": label, "digest": digest} for label, digest in recorded]
                draft = dict(draft, legacy=True,
                             fingerprint=photo_fingerprint(case["article_id"], photos, draft["revision"]))
            st.session_state.ai_draft = draft


def apply_merged_progress(case):
    for key in st.session_state.pop("clear_entry_widgets", []):
        st.session_state.pop(key, None)
    refresh = st.session_state.pop("merge_refresh", None)
    if not refresh:
        return
    mine, merged = refresh
    art = case["article_id"]
    epoch = st.session_state.epoch
    for field, key in (("matched", f"ident_{epoch}"), ("confirmed", f"check_saved_{epoch}"),
                       ("counts", _qty_key(art)), ("notes", "functional_notes"), ("prices", "sale_prices"),
                       ("route", "selected_route"), ("credit", "current_credit"), ("valuation", "valuation"), ("ai_draft", "ai_draft"),
                       ("observation_buffer", "observation_buffer"), ("review_backup", "review_backup"),
                       ("entry_buffers", "entry_buffers"),
                       ("cycle", "assessment_cycle")):
        if merged.get(field) == mine.get(field):
            continue
        value = merged.get(field)
        if value is None and field not in ("credit", "route"):
            st.session_state.pop(key, None)
        else:
            st.session_state[key] = tuple(value) if field == "cycle" else value
        if field == "counts":
            for row in value or []:
                for prefix, column in (("miss", "Missing"), ("dmg", "Damaged")):
                    st.session_state[f"{prefix}_{epoch}_{art}_{row['Number']}"] = row[column]
        if field in ("prices", "credit", "route"):
            widget = {"prices": f"price_{epoch}_{art}", "credit": f"credit_{epoch}", "route": f"route_{epoch}_{art}"}[field]
            st.session_state.pop(widget, None)
        if field == "entry_buffers":
            for name in (value or {}).keys() | (mine.get(field) or {}).keys():
                if (value or {}).get(name) != (mine.get(field) or {}).get(name):
                    st.session_state.pop(entry_widget_key(case["case_id"], name), None)
        if field == "observation_buffer":
            st.session_state.defect_form += 1
        if field == "ai_draft" and value:
            for prefix, decision in value.get("decisions", {}).items():
                st.session_state[prefix] = decision
                for suffix, entry in zip(("kind", "location", "note"), value.get("edits", {}).get(prefix, [])):
                    st.session_state[prefix + "_" + suffix] = entry


def _save_working_copy(store, case):
    if case.get("registered_by") != st.session_state.staff_account:
        return
    previous = st.session_state.work_baseline
    progress = dict(step=st.session_state.step, matched=_identity_on(), confirmed=_checklist_on(),
                    counts=st.session_state.get(_qty_key(case["article_id"]), []),
                    notes=st.session_state.functional_notes, credit=st.session_state.current_credit, prices=st.session_state.sale_prices,
                    route=st.session_state.selected_route, ai_draft=st.session_state.get("ai_draft"),
                    entry_buffers=st.session_state.get("entry_buffers", {}), review_backup=st.session_state.get("review_backup"),
                    observation_buffer=st.session_state.get("observation_buffer", {}),

                    valuation=st.session_state.get("valuation") or {},
                    cycle=st.session_state.get("assessment_cycle"))
    # Keep the baseline detached from mutable widget values and in database representation.
    progress = json.loads(json.dumps(progress))
    if previous != progress or case.get("progress", {}) != previous:
        try:
            merged = store.save_progress(case["case_id"], st.session_state.staff_account, previous, progress)
        except WorkingCopyConflict as conflict:
            st.warning("Two windows changed the same field. Your entries are still here. Choose which version to save.")
            choices = {}
            for path, (mine, latest) in conflict.fields.items():
                st.text(" / ".join(path))
                st.write("This window", mine)
                st.write("Saved version", latest)
                token = hashlib.sha256(json.dumps([path, mine, latest], sort_keys=True).encode()).hexdigest()
                options = ["Use saved version"] if path == ("assessment cycle",) else ["Keep my entry", "Use saved version"]
                choice = st.radio("Version to use", options, index=None, key=f"merge_{case['case_id']}_{token}")
                if choice:
                    choices[path] = "mine" if choice == "Keep my entry" else "saved"
            if not st.button("Save resolved entries", disabled=len(choices) != len(conflict.fields)):
                st.stop()
            try:
                merged = store.save_progress(case["case_id"], st.session_state.staff_account, previous, progress,
                                             resolution=(conflict.latest, choices))
            except ReviewConflict:
                st.rerun()
        except ReviewConflict as error:
            st.warning(str(error))
            st.button("Return to my items", on_click=open_workspace, args=("history",))
            st.stop()
        st.session_state.work_baseline = json.loads(json.dumps(merged))
        if any(merged.get(k) != progress.get(k) for k in merged.keys() | progress.keys() if k != "step"):
            st.session_state.merge_refresh = (progress, merged)
            st.rerun()


def _photo(label, name, data):
    return {"label": label, "name": name, "bytes": data, "digest": hashlib.sha256(data).hexdigest()}


def _load_photos(root: Path, case: dict, store) -> dict:
    if "intake_photos" in case:
        return {label: _photo(label, label, raw) for label, digest in case["intake_photos"].items()
                if (raw := store.archived_photo(digest)) is not None}
    photos = {}
    closeups = []
    for item in case.get("photo_paths") or []:
        path = root / item.get("path", "")
        if not path.is_file():
            continue
        label = (item.get("label") or path.name).strip()
        photo = _photo(label, path.name, path.read_bytes())
        if label == "Close-up" or label.startswith("Close-up "):
            closeups.append(photo)
        else:
            photos[label] = photo
    for index, photo in enumerate(closeups, start=1):
        label = f"Close-up {index}"
        photos[label] = {**photo, "label": label}
    return photos


def _is_closeup(label: str) -> bool:
    return label == "Close-up" or label.startswith("Close-up ")


def _closeup_photos() -> list[dict]:
    photos = st.session_state.photos
    numbered = []
    for label, photo in photos.items():
        if not _is_closeup(label):
            continue
        tail = label.removeprefix("Close-up").strip()
        numbered.append((int(tail) if tail.isdigit() else 0, photo))
    return [photo for _, photo in sorted(numbered, key=lambda item: item[0])]


def _ordered_photos() -> list[dict]:
    photos = st.session_state.photos
    overview = [photos[label] for label in OVERVIEW_SLOTS if label in photos]
    supplied = [p for label, p in photos.items() if label not in OVERVIEW_SLOTS and not _is_closeup(label)]
    return supplied + overview + _closeup_photos()


def _findings_key() -> str:
    article = st.session_state.article_id
    missing, damaged = _quantities({"article_id": article, "reported_missing": st.session_state.get("reported_missing", [])}, article)
    return evidence_key(st.session_state.article_id, st.session_state.defects, st.session_state.functional_notes,
                        st.session_state.get("photo_evidence"), {k: p["digest"] for k, p in st.session_state.photos.items()},
                        missing, damaged)


def _valuation_confirmed() -> dict | None:
    """The staff-confirmed grade and offer, while the findings it was based on still apply."""
    saved = st.session_state.get("valuation") or {}
    if (not _identity_on() or st.session_state.get("pending_inspection") or saved.get("grade") not in GRADES
            or saved.get("findings") != _findings_key()):
        return None
    return {key: saved.get(key) for key in ("grade", "offer", "offer_reason", "suggested_grade", "reference", "confirmed_by", "findings",
                                            "refund_issued", "confirmed_at")}
