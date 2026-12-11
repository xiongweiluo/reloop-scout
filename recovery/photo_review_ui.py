"""Photo evidence and the staff decisions made before physical inspection."""
import streamlit as st

from recovery.evidence import check_title
from recovery.presentation import reference_thumbnail, zoom_image
from recovery.release import minimum_requirements
from recovery.schemas import finding_groups, DEFECT_TYPES, STAFF_DEFECT_LABELS


def photo_gallery(photos, selection, match_digest):
    by_label = {p["label"]: p for p in photos}
    if st.session_state.get(selection) not in by_label:
        st.session_state[selection] = "Item photo" if match_digest and "Item photo" in by_label else next(iter(by_label))
    active = st.session_state[selection]
    photo = by_label[active]
    with st.container(key="condition_photo"):
        if reference_thumbnail(photo["bytes"]):
            matched = active == "Item photo" and photo["digest"] == match_digest
            zoom_image(photo["bytes"], "Used for matching" if matched else active)
        else:
            st.warning(f"{active} is unavailable. Replace this file to inspect it.")
    if len(photos) > 1:
        with st.container(key="condition_thumbs"):
            for start in range(0, len(photos), 3):
                for column, view in zip(st.columns(3), photos[start:start + 3]):
                    label = view["label"]
                    if thumbnail := reference_thumbnail(view["bytes"]):
                        zoom_image(view["bytes"], label, caption=False, preview=thumbnail, container=column)
                    column.button(label, key=f"{selection}_thumb_{label}", width="stretch",
                                  type="primary" if label == active else "secondary",
                                  on_click=st.session_state.update, args=({selection: label},))


def _priority_finding(defect):
    description = f"{defect.get('type', '')} {defect.get('note', '')}".casefold()
    return any(term in description for term in
               ("crack", "chip", "peel", "coating loss", "finish loss", "missing finish", "exposed",
                "splinter", "loose", "swollen", "deform", "delaminat", "broken"))


def _review_groups(draft, defects, owners):
    originals = finding_groups(defects, owners)
    if len(defects) < 2:
        return originals
    with st.expander("Group photos of the same mark"):
        split = st.checkbox("Start with each photo finding separate", key=f"{draft['key']}_split")
        groups = [[i] for i in range(len(defects))] if split else originals
        merged = []
        for group in groups:
            index = group[0]
            owner = owners[index] if owners else ""
            options = [i for i, other in enumerate(merged) if not owners or owners[other[0]] == owner]
            defect = defects[index]
            target = st.selectbox(
                f"{defect['location']} · {defect.get('photo_label') or 'Finding'}",
                [None, *options], key=f"{draft['key']}_group_{split}_{index}",
                format_func=lambda i: "Keep separate" if i is None
                else f"Group with {defects[merged[i][0]]['location']} · {defects[merged[i][0]].get('photo_label', '')}",
            )
            if target is None:
                merged.append(list(group))
            else:
                merged[target].extend(group)
        return merged


def _remember_edit(draft, prefix, original):
    draft.setdefault("decisions", {})[prefix] = st.session_state[prefix]
    current = draft.setdefault("edits", {}).get(prefix, original)
    draft["edits"][prefix] = tuple(st.session_state.get(f"{prefix}_{key}", value)
                                   for key, value in zip(("kind", "location", "note"), current))


def quality_feedback(quality):
    if isinstance(quality, str):
        st.info(quality, icon=":material/photo_camera:")
    elif quality:
        render = st.info if quality["status"] == "sufficient" else st.warning
        lines = [quality["summary"]]
        lines.extend(f"{t['photo_label'] or 'Additional view'} · {t['action']}" for t in quality["retakes"])
        render("\n\n".join(lines), icon=":material/photo_camera:")


def requires_decision(defect):
    text = f"{defect['type']} {defect.get('location', '')} {defect.get('note', '')}".casefold()
    terms = ("crack", "glass", "mould", "mold", "structural", "safety", "splinter", "possible", "possibly",
             "uncertain", "unclear", "may be", "might", "cannot confirm", "cannot determine")
    confidence = defect.get("confidence")
    return any(term in text for term in terms) or (confidence is not None and confidence < 0.7)


def finding_cards(draft, photos, prior=()):
    by_label = {p["label"]: p for p in photos}
    report = draft["report"]
    defects = report["defects"]
    st.header("Review photo findings")
    quality = report.get("photo_quality")
    quality_feedback(quality)
    owners = report.get("proposed_owners", {}).get("defects", ())
    groups = _review_groups(draft, defects, owners)
    groups.sort(key=lambda group: (not any(requires_decision(defects[i]) for i in group),
                                   not any(_priority_finding(defects[i]) for i in group)))
    if groups:
        st.caption("Compare each mark with its photo. Keep, edit or dismiss it before saving.")
    elif isinstance(quality, dict) and quality["status"] == "unassessable":
        st.write("The furniture condition could not be assessed from these photos.")
    else:
        st.write("No visual findings to review. Add any observations from your inspection.")
    accepted = []
    kept = 0
    pending = 0
    edits = draft.setdefault("edits", {})
    for indices in groups:
        defect = defects[indices[0]]
        members = "_".join(str(i) for i in sorted(indices))
        prefix = f"finding_{draft['key']}_{members}"
        original = (defect["type"], defect["location"], defect.get("note", ""))
        kind, location, note = edits.get(prefix, original)
        change_args = (draft, prefix, original)
        with st.container(border=True):
            st.markdown(f"**{kind.replace('_', ' ').capitalize()} · {location}**")
            st.write(note)
            labels = list(dict.fromkeys(defects[i]["photo_label"] for i in indices))
            with st.container(horizontal=True):
                for label in labels:
                    view = by_label.get(label)
                    thumbnail = reference_thumbnail(view["bytes"]) if view else None
                    if thumbnail:
                        zoom_image(view["bytes"], label, width=192, preview=thumbnail)
                    else:
                        st.caption(f"{label or 'Source photo'} · Preview unavailable")
            context = [entry for entry in prior if entry.get("photo_label") in labels
                       and entry.get("photo_label")]
            for entry in context:
                st.write(f"Staff note on the same photo · {entry['location']} · "
                         f"{entry.get('note') or entry['type']}")
            explicit = any(requires_decision(defects[i]) for i in indices)
            if prefix not in st.session_state:
                st.session_state[prefix] = draft.get("decisions", {}).get(prefix, None if explicit else "Keep")
            action = st.radio("Review finding", ["Keep", "Edit", "Dismiss"], horizontal=True, index=None,
                              label_visibility="collapsed", key=prefix, on_change=_remember_edit, args=change_args)
            if action is None:
                st.caption("Choose how to record this finding.")
                pending += 1
                continue
            if action == "Edit":
                kind = st.selectbox("Finding type", DEFECT_TYPES, index=DEFECT_TYPES.index(kind), key=prefix + "_kind",
                                    on_change=_remember_edit, args=change_args)
                location = st.text_input("Location", location, key=prefix + "_location",
                                         on_change=_remember_edit, args=change_args)
                note = st.text_input("Damage note", note, key=prefix + "_note",
                                     on_change=_remember_edit, args=change_args)
                edits[prefix] = kind, location, note
            if action != "Dismiss":
                group_id = f"{draft['key']}:{indices[0]}"
                for i in indices:
                    entry = dict(defects[i], observation_group=group_id)
                    if action == "Edit" or (kind, location, note) != original:
                        entry.update(type=kind, location=location.strip(), note=note.strip())
                    accepted.append((i, entry))
                kept += 1
    return sorted(accepted), kept, pending


def release_check_indices(report, product):
    """Keep catalogue requirements and follow-up on existing checks in the release record."""
    required = minimum_requirements(product)
    return [i for i, check in enumerate(report["checks"])
            if check.get("requirement") in required or check.get("existing_check_id")]


def suggested_checks(draft, product, required, accepted):
    report = draft["report"]
    catalogue = minimum_requirements(product)
    with st.expander("Required checks"):
        for requirement in catalogue:
            st.write(check_title({"requirement": requirement, "catalogue_only": True}))
        for index in required:
            check = report["checks"][index]
            if check.get("requirement") not in catalogue:
                st.write(check_title(check))
    kept = {index for index, _ in accepted}
    promoted, advisory = [], []
    for index, check in enumerate(report["checks"]):
        links = check.get("finding_indices") or []
        if index in required or (links and kept.isdisjoint(links)):
            continue
        advisory.append(index)
    if not advisory:
        return promoted, advisory
    st.subheader("Suggested follow-up checks")
    st.caption("Suggestions stay in the work order. Only checks you mark as required can put the item on hold.")
    saved = []
    for index in advisory:
        check = report["checks"][index]
        st.write(check["request"])
        st.caption(check["decision"])
        labels = check.get("photo_labels", [])
        if labels:
            st.caption("Photos · " + ", ".join(labels))
        action = st.selectbox("Use this check", ["Keep as suggestion", "Make required", "Ignore"],
                              key=f"{draft['key']}_advisory_{index}")
        if action == "Make required":
            promoted.append(index)
        elif action == "Keep as suggestion":
            saved.append(index)
    return promoted, saved


def observation_inputs(photos, key, initial=None):
    if initial:
        for suffix in ("type", "location", "note", "photos"):
            value = initial.get(suffix)
            if suffix == "photos":
                value = [label for label in (value or []) if any(p["label"] == label for p in photos)]
            if value is not None:
                st.session_state.setdefault(key + "_" + suffix, value)
    kind, location = st.columns([1.2, 2])
    defect = kind.selectbox("Defect", list(STAFF_DEFECT_LABELS), format_func=STAFF_DEFECT_LABELS.get, key=key + "_type")
    place = location.text_input("Location", key=key + "_location")
    note = st.text_input("Note", placeholder="Optional staff note", key=key + "_note")
    selected = st.multiselect("Link existing photos (optional)", [p["label"] for p in photos], key=key + "_photos")
    uploads = st.file_uploader("Upload supporting photos (optional)", type=["jpg", "jpeg", "png", "webp"],
                               accept_multiple_files=True, key=key + "_uploads")
    return dict(type=defect, location=place.strip(), note=note.strip(),
                photo_label=next(iter(selected), "")), selected, uploads


def observation_attachments(store, photos, selected, uploads):
    attachments = {}
    for photo in photos:
        if photo["label"] in selected:
            if not reference_thumbnail(photo["bytes"]):
                raise ValueError(f"Replace the unreadable image {photo['label']} or unlink it.")
            attachments[photo["label"]] = store.archive_photo(photo["bytes"])
    for i, upload in enumerate(uploads, 1):
        raw = upload.getvalue()
        if not reference_thumbnail(raw):
            raise ValueError(f"Choose a readable image for {upload.name}.")
        label = f"Supporting photo {i} · {upload.name}"
        attachments[label] = store.archive_photo(raw)
    return attachments


def draft_observations(draft, photos, store):
    notes = draft.setdefault("staff_notes", [])
    prefix = draft["key"]
    for index, entry in enumerate(notes):
        st.write(f"**Staff observation** · {entry['location']}")
        if entry["photo_label"]:
            st.caption(entry["photo_label"])
        st.write(entry["note"])
        if st.button("Remove observation", key=f"{prefix}_remove_{index}"):
            notes.pop(index)
            st.rerun()
    with st.expander("Add staff observation"):
        with st.form(f"{prefix}_add_observation_{draft.get('note_sequence', 0)}"):
            entry, selected, uploads = observation_inputs(photos, f"{prefix}_{draft.get('note_sequence', 0)}")
            add = st.form_submit_button("Add to this review")
        if add:
            if not entry["location"]:
                st.warning("Add a location, for example top panel.")
            else:
                try:
                    entry["supporting_photos"] = observation_attachments(store, photos, selected, uploads)
                except ValueError as exc:
                    st.warning(str(exc))
                    return notes
                entry["note"] = entry["note"] or entry["type"].replace("_", " ").capitalize()
                notes.append(entry)
                draft["note_sequence"] = draft.get("note_sequence", 0) + 1
                st.rerun()
    return notes
