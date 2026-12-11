"""Recovery Desk. Streamlit entry point for the staff inspection flow."""
from __future__ import annotations

import hashlib
import html
import json
import os
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv

from recovery.assessment_session import (
    _valuation_confirmed,
    _apply_pending_case,
    _case_status,
    _checklist_on,
    _desk_order,
    _ensure_session,
    _fitting_count_row,
    _identity_on,
    _load_assessment,
    _qty_key,
    _restore_evidence,
    _save_working_copy,
    apply_merged_progress,
    _snapshot,
    _step_name,
    go_to_step,
)
from recovery.catalog import Catalog
from recovery.condition_page import (
    _collect_photo_review,
    _step_photos,
)
from recovery.evaluation_ui import render as render_case_evaluation
from recovery.evidence import release_gaps
from recovery.intake_ui import normalize_article
from recovery.llm import (
    AgentUnavailable,
    api_key,
    ask_agent,
    codex_mode,
    model_name,
    offline_mode,
)
from recovery.narration import desk_note
from recovery.order_page import (
    _fitting_history,
    _hold_handoff,
    _order_details,
    _order_parts,
    _step_options,
    _team_orders,
    _step_ticket,
    _stock_receipt,
)
from recovery.photo_jobs import resume_queued_jobs, review_status
from recovery.presentation import (
    _money,
    _step_actions,
    case_banner,
    case_facts,
    case_label,
    focus_new_step,
    reference_thumbnail,
    theme,
    zoom_image,
)
from recovery.receiving import open_workspace, receiving_home, registrations
from recovery.review import inspection_hold as _inspection_hold
from recovery.handoff import has_seller, team_for
from recovery.review import ReviewConflict, last_inspection
from recovery.review import order_state as _order_state
from recovery.review import reopened_draft
from recovery.scanning import scan_label
from recovery.signin import sign_in, sign_out_button, team_assignments
from recovery.study_ui import render as render_employee_study
from recovery.tickets import TicketStore
from recovery.workflow import STEP_TITLES, next_assessment_task, restored_step

ROOT = Path(__file__).resolve().parent
STEPS = {step: f"{number} · {title}" if number else title
         for number, (step, title) in enumerate(STEP_TITLES.items())}
if not offline_mode() and not codex_mode():
    load_dotenv(ROOT / ".env")
st.set_page_config(page_title="ReLoop Scout", page_icon="▣", layout="wide", initial_sidebar_state="collapsed")
theme()


@st.cache_data(show_spinner=False, max_entries=4)
def _desk_catalog(root, file_versions):
    return Catalog.load(root)


@st.cache_resource(show_spinner=False)
def _desk_store(root, store_version=TicketStore.schema_version, staff_teams=None):
    # Reinitialize the store after a schema update in a running workbench.
    store = TicketStore(root / "var" / "recovery.db", catalog_root=root, staff_teams=staff_teams)
    resume_queued_jobs(store)
    return store


def main() -> None:
    participant_view = os.getenv("RECOVERY_PARTICIPANT_VIEW", "")
    if participant_view:
        views = {"practice": render_case_evaluation, "study": render_employee_study}
        if participant_view not in views:
            st.error("Choose practice or study for RECOVERY_PARTICIPANT_VIEW.")
            return
        with st.container(key="research_surface"):
            views[participant_view](ROOT / "var" / "evaluation.db")
        return
    if not st.session_state.get("staff_account"):
        sign_in()
        return
    data = ROOT / "data"
    versions = tuple((data / name).stat().st_mtime_ns for name in
                     ("products.json", "parts.json", "cases.json", "stock.json", "assumptions.json"))
    catalog = _desk_catalog(ROOT, versions)
    store = _desk_store(ROOT, TicketStore.schema_version, team_assignments())
    active_case = st.session_state.get("pending_case") or st.session_state.get("loaded_case")
    local_cases = store.workspace_components(active_case)
    catalog.cases.extend({**row, "received_at_desk": True} for row in local_cases)
    cases = [c for c in catalog.internal_cases() if c["article_id"] in catalog.products_by_id]
    _ensure_session()
    _apply_pending_case(catalog, store)
    st.session_state.step = restored_step(st.session_state.step)
    case_ids = [row["case_id"] for row in cases]
    archive_id = st.session_state.get("historical_order")
    has_item = st.session_state.loaded_case in case_ids and not archive_id
    workspace = _workspace_shell(has_item)
    if archive_id:
        with workspace:
            order = store.get(archive_id)
            st.title("Historical work order")
            if st.button("Return to items"):
                del st.session_state.historical_order
                go_to_step(0)
            if notice := st.session_state.pop("flash", None):
                st.success(notice)
            if order:
                st.caption(f"Article number {order['article_id']} · Item outside the current catalogue")
                _order_details(catalog, store, order)
            else:
                st.info("This work order is unavailable.")
        return
    if not has_item:
        with workspace:
            view = st.session_state.get("workspace_view", "home")
            if view == "scan":
                receiving_home(catalog, store)
            elif view == "orders":
                _team_orders(catalog, store, cases)
            else:
                registrations(catalog, store, home=view == "home")
        return

    case = catalog.case(st.session_state.loaded_case)
    apply_merged_progress(case)
    st.session_state.setdefault("current_credit", case.get("buyback_credit"))
    order = _desk_order(store, case["case_id"], st.session_state.step)
    _load_assessment(order or store.latest_for_case(case["case_id"]), case, catalog, store)
    product = _product_or_none(catalog, st.session_state.article_id)
    packet = store.photo_evidence(case["case_id"])
    _restore_evidence(store, case, packet)
    if case.get("confirmed_valuation"):
        st.session_state.valuation = case["confirmed_valuation"]
    _collect_photo_review(store, case, product, packet)
    if st.session_state.step == 5 and case.get("progress", {}) != st.session_state.work_baseline:
        with workspace:
            _save_working_copy(store, case)
    status, tone = _case_status(order)
    with workspace:
        with st.container(key="top_line", horizontal=True, vertical_alignment="center"):
            st.markdown(f'<div class="case-path">Item ID <span>·</span> <strong>{html.escape(case["case_id"])}</strong></div>',
                        unsafe_allow_html=True)
            st.button("Scan new item", icon=":material/barcode_scanner:", on_click=open_workspace, args=("scan",))
        case_banner(case, product, status, tone)
        with st.container(key="mobile_steps"):
            step = st.session_state.step
            with st.expander(f"Steps · {STEPS[step]}", key=f"step_menu_{step}"):
                for target, label in STEPS.items():
                    st.button(label, key=f"mobile_nav_{target}", width="stretch", disabled=target == step,
                              on_click=st.session_state.update, args=({"step": target},))
        with st.container(key="task_surface"):
            if case.get("intake_id") and sum(c.get("intake_id") == case["intake_id"] for c in cases) > 1:
                with st.expander("Items received together", expanded=bool(st.session_state.get("received_notice"))):
                    siblings = [c for c in cases if c.get("intake_id") == case["intake_id"]]
                    st.caption(f"Delivery {case['intake_id']} · Item in delivery {case['component_id']}")
                    for sibling in siblings:
                        sibling_order = store.open_for_case(sibling["case_id"])
                        st.caption(f"{sibling['component_id']} · {sibling['article_id']} · {_order_state(sibling_order) if sibling_order else 'No active order'}")
                        if sibling["case_id"] != case["case_id"] and st.button(
                            f"View photos and checks · {case_label(catalog, sibling)}", key=f"sibling_{sibling['case_id']}"
                        ):
                            st.session_state.pending_case = sibling["case_id"]
                            st.session_state.pending_case_step = 2
                            st.rerun()
                    st.caption("Each work order covers one physical item.")
            if product is None:
                st.error(f"Article {st.session_state.article_id} is missing from the catalogue.")
            else:
                job = st.session_state.get("photo_jobs", {}).get(case["case_id"])
                if job:
                    review_status(store, case["case_id"], "review", job["fingerprint"])
                _render_step(catalog, store, case, product, order)
                step = st.session_state.step
                order_stage = None
                if step == 5 and order:
                    checks_pending = _inspection_hold(order) and bool(release_gaps(product, packet))
                    order_stage = (order["ticket_id"], order["status"], order["revision"], checks_pending)
                focus_new_step(case["case_id"], step, order_stage)
                if st.toggle("Ask the recovery assistant", key="show_assistant"):
                    _render_agent(catalog, store, case, product)
    _save_working_copy(store, case)


def _workspace_shell(has_item):
    with st.container(key="desk_columns"):
        navigation, content = st.columns([1, 4.4], gap="medium")
    with navigation, st.container(key="case_tools"):
        st.markdown('<div class="desk-brand"><span class="brand-mark" aria-hidden="true">◈</span>'
                    '<span>Buyback &amp; resale</span></div>', unsafe_allow_html=True)
        with st.container(key="workspace_links"):
            for view, label, icon in (("home", "Workbench", "dashboard"), ("history", "My items", "folder_open"),
                                      ("orders", "Team work orders", "assignment")):
                active = not has_item and st.session_state.get("workspace_view", "home") == view
                st.button(label, key="global_" + view, width="stretch", icon=f":material/{icon}:",
                          type="primary" if active else "secondary", on_click=open_workspace, args=(view,))
        if has_item:
            _step_navigation()
        with st.container(key="staff_profile"):
            with st.popover(st.session_state.staff_account, icon=":material/account_circle:", width="stretch"):
                sign_out_button()
    return content.container(key="workspace")


def _step_navigation():
    completed = {1: _identity_on(), 2: _valuation_confirmed() is not None, 3: _checklist_on()}
    icons = ("dashboard", "barcode_scanner", "photo_library", "category", "alt_route", "assignment", "fact_check")
    with st.container(key="nav_steps"):
        for index in list(STEPS):
            label = STEPS[index]
            if st.button(label, key=f"nav_{index}", width="stretch",
                         icon=":material/check_circle:" if completed.get(index) else f":material/{icons[index]}:",
                         help="Completed for this item" if completed.get(index) else None,
                         type="primary" if st.session_state.step == index else "secondary"):
                go_to_step(index)


def _render_step(catalog: Catalog, store: TicketStore, case: dict, product: dict, order) -> None:
    step = st.session_state.step
    if step == 0:
        _step_case(catalog, store, case, product, order)
    elif step == 1:
        _step_identity(catalog, store, case, product)
    elif step == 2:
        _step_photos(catalog, store, case, product, order)
    elif step == 3:
        _step_parts(catalog, case, product, store, order)
    elif step == 4:
        _step_options(catalog, store, case, product)
    else:
        _step_ticket(catalog, store, case, product, order)


def _step_case(catalog: Catalog, store: TicketStore, case: dict, product: dict, order) -> None:
    handover, reference = st.columns([1.35, 1], gap="small")
    with handover, st.container(key="case_handover"):
        order_status = order["status"] if order else None
        archived = order_status in ("closed", "cancelled")
        title = {"closed": "Completed work order", "cancelled": "Cancelled work order"}.get(order_status, "Current work order")
        if order_status == "closed":
            st.header("Work order complete")
            st.caption(f"{order['ticket_id']} · {order['route_title']}")
        else:
            st.header("Next step")
        with _step_actions():
            open_label = f"View {title.lower()}" if archived else "Open this work order"
            if order and st.button(open_label, type="primary"):
                st.session_state[f"open_saved_order_{case['case_id']}"] = order["ticket_id"]
                go_to_step(5)
            if (not order or order_status == "cancelled") and _identity_on():
                target, label = next_assessment_task(product, st.session_state.photo_evidence, matched=True,
                                                     counted=_checklist_on(), draft=st.session_state.get("ai_draft"))
                if st.button(label, type="secondary" if archived else "primary"):
                    go_to_step(target)
            if order_status != "closed" and not _identity_on():
                if st.button("Match product", type="secondary" if order else "primary"):
                    go_to_step(1)
        for claim in case.get("seller_claims", []):
            st.write("Customer notes (unverified)", claim)
        if case.get("seller_source"):
            st.caption("Source of customer notes · " + case["seller_source"])
        st.subheader("Staff notes")
        staff_note = case.get("intake")
        if staff_note and staff_note != "New physical intake.":
            st.write(staff_note)
        findings = [f"- {d.get('type', 'mark')} on {d.get('location', 'unspecified')}"
                    for d in case.get("declared_defects") or []]
        parts = {row["part_id"]: row for row in catalog.parts_for(product["article_id"])}
        for row in case.get("reported_missing") or []:
            part = parts.get(row["part_id"], {})
            name = part.get("name") or "part"
            findings.append(f"- Reported missing at intake: {row['qty']} × {name} ({row['part_id']})")
        if findings:
            st.markdown("\n".join(findings))
        elif not staff_note or staff_note == "New physical intake.":
            st.write("No staff notes yet.")
    with handover, st.container(key="order_summary"):
        st.header("Work order details" if order_status == "closed" else title)
        if order:
            st.write(f"{order['ticket_id']} · {_order_state(order)}")
            allocations = store.allocations(order["ticket_id"])
            if archived:
                if order_status == "closed":
                    _stock_receipt(catalog, order)
                if allocations:
                    if order_status == "closed":
                        st.markdown("#### Fitting history for this work order")
                    _order_parts(catalog, order, allocations)
            else:
                active = [row for row in allocations if row["state"] in ("reserved", "legacy_unreconciled")]
                if active:
                    _order_parts(catalog, order, active)
                else:
                    st.caption("No parts currently reserved on this order.")
            if order["route_id"] == "hold_for_inspection" and order["status"] in ("approved", "in_progress", "inspection"):
                _hold_handoff(order, catalog.product(case["article_id"]), st.session_state.photo_evidence)
            if order["status"] == "reassessment":
                st.info("Inspection passed · choose an action and save a revised draft before approval.")
        else:
            st.caption("No active work order.")
            identity = "Confirmed" if _identity_on() else "Match pending"
            fittings = "Confirmed" if _checklist_on() else "Count pending"
            if not parts:
                fittings = "No catalogue list"
            st.markdown(f'<dl class="rd-checks"><div><dt>Product match</dt><dd>{identity}</dd></div>'
                        f'<div><dt>Fittings count</dt><dd>{fittings}</dd></div></dl>', unsafe_allow_html=True)
    with reference, st.container(key="item_reference"):
        st.header("Product details")
        if st.session_state.photos:
            label, image = next(iter(st.session_state.photos.items()))
            raw, caption = image["bytes"], f"Item photo · {label}"
        elif catalogue_image := _catalogue_image(product):
            raw, caption = catalogue_image.read_bytes(), "Catalogue photo"
        else:
            raw, caption = None, ""
        if raw:
            thumbnail = reference_thumbnail(raw)
            if thumbnail:
                zoom_image(raw, caption, preview=thumbnail)
            else:
                st.caption("Photo preview unavailable.")
        valuation = _valuation_confirmed()
        if valuation:
            offer = _money(product.get("currency") or "CHF", valuation["offer"])
        elif (credit := st.session_state.get("current_credit", case.get("buyback_credit"))) is not None:
            offer = _money(product.get("currency") or "CHF", credit)
        else:
            offer = "Set in Photos & condition"
        case_facts(_money(product.get("currency") or "CHF", product.get("retail_price")), offer if has_seller(case) else None,
                   product.get("manual_id") or "—")
        links = []
        if product.get("product_url"):
            links.append(f"[Product page]({product['product_url']})")
        if product.get("manual_url"):
            links.append(f"[Assembly manual]({product['manual_url']})")
        if links:
            st.markdown(" · ".join(links))


def _step_identity(catalog: Catalog, store, case: dict, product: dict) -> None:
    epoch = st.session_state.epoch
    scan_key = f"scan_{epoch}"
    ident_key = f"ident_{epoch}"
    if scan_key not in st.session_state:
        needs_scan = case.get("received_at_desk") and not st.session_state.get(ident_key)
        st.session_state[scan_key] = "" if needs_scan else st.session_state.article_id
    st.header("Match product")
    notice = st.session_state.pop("received_notice", None)
    if notice and notice[0] == case["case_id"]:
        count = notice[1]
        st.success(f"Received {count} item{'s' if count != 1 else ''} under {case['intake_id']}. "
                   f"Check the label on item {case['component_id']}.")
    if _identity_on():
        digest = case.get("intake_photos", {}).get("Item photo")
        raw = store.archived_photo(digest) if digest else None
        preview = reference_thumbnail(raw) if raw else None
        image = _catalogue_image(product)
        if preview and image:
            with st.container(key="match_switch"):
                view = st.radio("Matching photos", ["Your photo", "Catalogue"], horizontal=True,
                                key=f"match_view_{case['case_id']}", label_visibility="collapsed")
            with st.container(key="match_supplied" if view == "Your photo" else "match_catalogue"):
                supplied, matched = st.columns(2)
            zoom_image(raw, "Your matching photo", preview=preview, container=supplied)
            zoom_image(image, "Catalogue photo", container=matched)
        elif preview:
            zoom_image(raw, "Your matching photo", preview=preview)
        elif image:
            zoom_image(image, "Catalogue photo", width=320)
        else:
            st.caption("No product photo available.")
        return
    with st.container():
        st.caption(f"Registered product · {product['name']} · {product['article_id']}")
        st.write("Scan the QR code or barcode on the furniture label, or enter its 8-digit article number. Compare the product below with the furniture in front of you.")
        received, article = scan_label(f"match_scan_{epoch}")
        if received:
            _fill_article_number(scan_key, ident_key, article or "")
            if article not in catalog.products_by_id:
                st.session_state.identity_error = (
                    f"Article {article} is not in the local catalogue. Check the printed number."
                    if article else "No supported article number was read. Enter the number printed on the label."
                )

        def clear_changed_label():
            st.session_state.identity_error = ""
            if normalize_article(st.session_state[scan_key]) != case["article_id"]:
                st.session_state[ident_key] = False

        scanned = normalize_article(st.text_input("Article number on label", key=scan_key, on_change=clear_changed_label,
                                                 width=360))
        candidate = catalog.products_by_id.get(scanned)
        if candidate:
            with st.container(key="match_candidate", horizontal=True, vertical_alignment="center"):
                photo = _catalogue_image(candidate)
                if photo:
                    zoom_image(photo, candidate["name"], width=112, caption=False)
                with st.container(width="content"):
                    st.markdown(f"**{candidate['name']}** · {candidate.get('variant') or ''}")
                    st.caption(f"Catalogue product · Article number {scanned}")
        confirmed = bool(st.session_state.get(ident_key))
        if st.session_state.get("identity_error"):
            st.error(st.session_state.identity_error)
        with st.expander("Search by product name"):
            query = st.text_input("Product name or article number", placeholder="Name, variant, or article number")
            matches = catalog.search(query) if query.strip() else []
            if query.strip() and not matches:
                st.info("No matching articles.")
            for start in range(0, len(matches), 3):
                columns = st.columns(3)
                for column, item in zip(columns, matches[start:start + 3]):
                    with column:
                        _catalogue_card(item, scan_key, ident_key)

        with st.container(horizontal=True):
            if st.button("Confirm match", type="secondary" if confirmed else "primary"):
                st.session_state.identity_error = ""
                if scanned not in catalog.products_by_id:
                    st.session_state.identity_error = (f"Article {scanned} was not found. Recheck the physical label."
                                                       if scanned else "Enter the 8-digit number from the physical label.")
                    st.rerun()
                if scanned != case["article_id"]:
                    st.session_state.identity_error = (
                        f"Label {scanned} differs from this item ({case['article_id']}). "
                        "Choose Scan new item to register another piece, or My items to resume a registration."
                    )
                    st.session_state[ident_key] = False
                else:
                    st.session_state[ident_key] = True
                st.rerun()


def _fill_article_number(scan_key, ident_key, article_id):
    st.session_state[scan_key] = article_id
    st.session_state[ident_key] = False
    st.session_state.identity_error = ""


def _catalogue_card(product: dict, scan_key: str, ident_key: str) -> None:
    image = _catalogue_image(product)
    if image is not None:
        zoom_image(image, product["name"], caption=False)
    else:
        st.caption("Catalogue image unavailable")
    st.markdown(f"**{html.escape(product['name'])}**")
    st.caption(product.get("variant") or "")
    st.write(f"{product['article_id']} · {_money(product.get('currency') or 'CHF', product.get('retail_price'))}")
    if product.get("product_url"):
        st.markdown(f"[Product page]({product['product_url']})")
    st.button("Use article number", key=f"pick_{product['article_id']}", width="stretch",
              on_click=_fill_article_number, args=(scan_key, ident_key, product["article_id"]))


def _catalogue_image(product: dict) -> Path | None:
    raw = str(product.get("image") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT / path
    return path if path.is_file() else None


def _step_parts(catalog: Catalog, case: dict, product: dict, store, order) -> None:
    st.header("Check fittings")
    reopened = reopened_draft(order)
    if reopened:
        _fitting_history(catalog, order, store.allocations(order["ticket_id"]))
        st.write("Count the fittings missing or damaged now, including concealed fittings. Confirm the count for this repair.")
    else:
        st.write("Count each fitting, including concealed fittings. Enter how many are missing or damaged, then confirm the count.")
    parts = catalog.parts_for(product["article_id"])
    if not parts:
        st.warning("No fittings list is available for this product. Check the fittings in person. No fittings will be reserved on this work order.")
        if _step_actions().button("Continue without a fittings list", type="primary"):
            st.session_state[f"check_saved_{st.session_state.epoch}"] = True
            go_to_step(4)
        return
    reported = {}
    if not reopened and product["article_id"] == case.get("article_id"):
        for row in case.get("reported_missing") or []:
            reported[row["part_id"]] = int(row["qty"])
    alias_notes = []
    prior = {}
    for row in st.session_state.get(_qty_key(product["article_id"])) or []:
        prior[str(row["Number"])] = row
    rows = []
    for part in parts:
        aliases = part.get("also_marked") or []
        if aliases:
            alias_notes.append(f"{part['name']} {part['part_id']} may be marked {', '.join(aliases)}.")
        part_id = str(part["part_id"])
        image = _catalogue_image(part)
        with st.container(key=f"fitting_{part_id}"):
            fitting, missing_col, damaged_col = st.columns(
                [2, 1, 1], vertical_alignment="center"
            )
            name = part["name"]
            if not part.get("visible_in_photo"):
                name += " (hidden)"
            expected = int(part.get("expected_qty") or 0)
            info = f"Expected {expected}"
            if part.get("dummy"):
                info += " · Prototype fitting estimate"
            if part_id in reported:
                info += f" · Reported missing on arrival: {reported[part_id]}"
            with fitting.container(horizontal=True, vertical_alignment="center"):
                if image is not None:
                    zoom_image(image, f"{name} · {part_id}", width=76, caption=False)
                with st.container(width="content"):
                    st.markdown(f"**{name}** · {part_id}")
                    st.caption(info if image is not None else info + " · No reference image")
            miss_key = f"miss_{st.session_state.epoch}_{product['article_id']}_{part_id}"
            damage_key = f"dmg_{st.session_state.epoch}_{product['article_id']}_{part_id}"
            if miss_key not in st.session_state:
                seed = prior.get(part_id) or {}
                st.session_state[miss_key] = int(seed.get("Missing", reported.get(part_id, 0)))
                st.session_state[damage_key] = int(seed.get("Damaged") or 0)
            miss = missing_col.number_input("Missing", min_value=0, step=1, key=miss_key)
            damaged = damaged_col.number_input("Damaged", min_value=0, step=1, key=damage_key)
            if miss + damaged > expected:
                st.error(f"Recount {part_id}: {miss + damaged} marked missing or damaged, {expected} expected.")
        rows.append(_fitting_count_row(part, miss, damaged))
    if prior and rows != list(prior.values()):
        st.session_state[f"check_saved_{st.session_state.epoch}"] = False
    st.session_state[_qty_key(product["article_id"])] = rows
    excessive = [r["Number"] for r in rows if r["Missing"] + r["Damaged"] > r["Expected"]]
    if alias_notes:
        with st.expander("Alternate numbers printed on some bags"):
            for note in alias_notes:
                st.write(note)
    footer = st.container(key="fitting_totals")
    footer.caption(f"{sum(r['Missing'] for r in rows)} missing · {sum(r['Damaged'] for r in rows)} damaged")
    if footer.button("Confirm count and continue", type="primary", disabled=bool(excessive)):
        packet = st.session_state.photo_evidence or {}
        try:
            revised = store.reconcile_fittings(case["case_id"], product["article_id"], rows, packet.get("revision", 0))
        except ReviewConflict as exc:
            st.warning(str(exc))
            return
        st.session_state[f"check_saved_{st.session_state.epoch}"] = True
        if revised or (st.session_state.get("valuation") and not _valuation_confirmed()):
            st.session_state.selected_route = None
            st.session_state.pop("closed_photo_review", None)
            st.session_state.fitting_recheck = case["case_id"]
            go_to_step(2)
        go_to_step(4)


def _render_agent(catalog: Catalog, store: TicketStore, case: dict, product: dict | None) -> None:
    st.markdown("### Ask assistant")
    if product is None:
        st.caption("No catalogue product is linked to this item.")
        return
    if st.session_state.step == 5:
        visible = _desk_order(store, case["case_id"], 5)
        if visible and visible["status"] in ("closed", "cancelled", "approved", "in_progress", "inspection"):
            team = team_for(visible["route_id"])
            status = visible["status"]
            message = {
                "closed": f"{team} completed this order. No further handoff is needed.",
                "cancelled": "This order was cancelled. Review its history in Team work orders.",
                "approved": (f"{team} confirmed receipt." if visible.get("received_by")
                             else f"Sent to {team}. Awaiting receipt."),
                "in_progress": f"{team} is working on this order.",
                "inspection": f"{team} is inspecting this item.",
            }[status]
            st.info(f"{visible['ticket_id']} · {message}")
            return
    parts = catalog.parts_for(product["article_id"])
    ticket = store.open_for_case(case["case_id"])
    result = last_inspection(ticket)
    snapshot = _snapshot(case, product)
    if result and result["outcome"] == "passed":
        snapshot = result["evidence"]
    elif ticket and ticket["route_id"] == "hold_for_inspection" and ticket["review"] and ticket["status"] != "draft":
        snapshot = dict(ticket["review"]["inspection"])
        if packet := st.session_state.photo_evidence:
            snapshot["photo_evidence"] = packet
    current_evaluation = store.evaluate(snapshot, catalog, result)
    evaluation = current_evaluation if result or _step_name() == "decision" else None
    step = "decision" if result else _step_name()
    if ticket and _inspection_hold(ticket):
        step = "inspection"
    note = desk_note(
        step,
        case=case,
        product=product,
        parts=parts,
        evaluation=evaluation,
        identity_confirmed=_identity_on(),
        checklist_confirmed=_checklist_on(),
    )
    st.markdown(f'<div class="note">{html.escape(note)}</div>', unsafe_allow_html=True)
    if st.button("Review condition checks", key="agent_checks"):
        go_to_step(2)
    if st.button("Compare action estimates", key="agent_calculation"):
        go_to_step(4)
    inputs = {key: snapshot.get(key) for key in (
        "case_id", "article_id", "defects", "missing_qty", "damaged_qty", "sale_price", "buyback_credit",
        "functional_notes", "identity_confirmed", "checklist_confirmed", "photos")}
    context = hashlib.sha256(json.dumps({
        "inputs": inputs,
        "ticket": {key: ticket[key] for key in ("ticket_id", "revision", "status")} if ticket else None,
        "selected_route": st.session_state.selected_route,
        "evidence_revision": (snapshot.get("photo_evidence") or {}).get("revision"),
        "evaluation": current_evaluation,
    }, sort_keys=True).encode()).hexdigest()
    replies = [m for m in st.session_state.messages if m["role"] == "assistant" and not m.get("failed")]
    needs_update = bool(replies and replies[-1].get("context") != context)
    with st.container(key="assistant_transcript", border=bool(st.session_state.messages)):
        if not st.session_state.messages and not offline_mode():
            st.caption("Ask why a route is closed, or to explain the net figure. Prices come from the calculator, not from the model.")
        for message in st.session_state.messages:
            who = "You" if message["role"] == "user" else "AI assistant"
            st.markdown(f"**{who}**")
            if message["role"] == "assistant" and message.get("context") != context and not message.get("failed"):
                with st.expander("Earlier reply · inputs changed"):
                    st.write(message["content"])
                continue
            st.write(message["content"])
            if message.get("tools"):
                st.caption("Tools: " + ", ".join(message["tools"]))
    if offline_mode():
        st.caption("Offline session · use the staff checklist for inspection.")
        return
    if not codex_mode() and not (api_key() and model_name()):
        st.caption("Set OPENAI_API_KEY and OPENAI_MODEL to enable AI, or continue with the checklist.")
        return
    st.caption(f"Model {model_name()}" + (" · Codex / ChatGPT subscription" if codex_mode() else ""))
    if st.session_state.messages and st.session_state.messages[-1].get("failed"):
        if st.button("Retry last question"):
            st.session_state.messages.pop()
            question = st.session_state.messages.pop()["content"]
            _converse(catalog, store, snapshot, question, context, current_evaluation)
    st.caption("The assistant explains the available actions. Record your findings under Condition checks and approve the work order under Review work order.")
    if st.button("Get updated recommendation" if needs_update else "Explain the recommendation", width="stretch"):
        _converse(
            catalog,
            store,
            snapshot,
            "What action do you recommend for this item, and what should I check next?", context, current_evaluation,
        )
    with st.form("ask", clear_on_submit=True):
        question = st.text_input("Question", label_visibility="collapsed", placeholder="Why is direct sale closed?")
        asked = st.form_submit_button("Send question", width="stretch")
    if asked and question.strip():
        _converse(catalog, store, snapshot, question.strip(), context, current_evaluation)


def _converse(catalog, store, snapshot, question: str, context, evaluation) -> None:
    st.session_state.messages.append({"role": "user", "content": question, "context": context})
    active = [m for m in st.session_state.messages if m.get("context") == context and not m.get("failed")]
    try:
        with st.spinner("Checking the tools..."):
            text, tools = ask_agent(active, snapshot, catalog, store, evaluation=evaluation)
    except AgentUnavailable as exc:
        st.session_state.messages.append({"role": "assistant", "content": str(exc), "failed": True})
    else:
        st.session_state.messages.append({"role": "assistant", "content": text, "tools": tools, "context": context})
    st.rerun()


def _product_or_none(catalog: Catalog, article_id: str) -> dict | None:
    try:
        return catalog.product(article_id)
    except KeyError:
        return None


main()
