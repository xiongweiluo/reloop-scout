"""Disposition selection, approval and work-order handoff."""
from __future__ import annotations

import hashlib
import json

import streamlit as st

from recovery.assessment_session import (
    _evaluation,
    _valuation_confirmed,
    _ordered_photos,
    _sale_price,
    _snapshot,
    _ticket_blocker,
    go_to_step,
)
from recovery.catalog import Catalog
from recovery.handoff import TEAMS, handoff, has_seller, team_for
from recovery.receiving import open_workspace
from recovery.decisions import route_by_id
from recovery.disclosure import disclosure_ready, disclosure_required, subjects
from recovery.evidence import check_title, release_gaps
from recovery.evidence_ui import check_form, ownership_form, show_evidence
from recovery.presentation import _money, _step_actions, buffered_text, review_changes, route_picker
from recovery.review import STATUS_LABELS, ReviewConflict, approved_decision, decision_comparison, handoff_blocker, valuation_matches
from recovery.review import inspection_hold as _inspection_hold
from recovery.review import last_inspection
from recovery.review import order_state as _order_state
from recovery.review import reopened_draft, ticket_review
from recovery.schemas import ticket_document_from_row
from recovery.tickets import TicketStore, changed_item_photos
from recovery.work_order_ui import order_figures, order_findings, order_summary, show_conclusions


def _step_options(catalog: Catalog, store: TicketStore, case: dict, product: dict) -> None:
    st.header("Choose action")
    ticket = store.open_for_case(case["case_id"])
    result = last_inspection(ticket)
    if result and result["outcome"] == "passed" and ticket["status"] in ("reassessment", "draft"):
        _reassess_ticket(store, catalog, ticket, result, choose=True)
        return
    if ticket and ticket["status"] in ("approved", "in_progress", "inspection"):
        if _inspection_hold(ticket):
            st.warning(f"{ticket['ticket_id']} is on hold. Record the inspection result in Team work orders.")
            label = "Open inspection order"
        else:
            st.info(f"{ticket['ticket_id']} · {_order_state(ticket)}")
            label = "Open work order"
        if _step_actions().button(label, type="primary"):
            st.session_state[f"open_saved_order_{case['case_id']}"] = ticket["ticket_id"]
            go_to_step(5)
        return
    prerequisite = _ticket_blocker(None)
    if prerequisite and prerequisite[0] != 4:
        target, reason, label = prerequisite
        st.info(reason)
        if _step_actions().button(label, type="primary"):
            if target == 2:
                st.session_state.pop("closed_photo_review", None)
            go_to_step(target)
        return
    packet = st.session_state.photo_evidence
    gaps = release_gaps(product, packet)
    evaluation = _evaluation(catalog, store, case, product)
    available = [r for r in evaluation["routes"] if r["eligible"]]
    if gaps:
        st.warning(f"{len(gaps)} check{'s' if len(gaps) != 1 else ''} still need attention before recovery.")
        for gap in gaps:
            st.write(f"- {check_title(gap)}" if gap.get("requirement") or gap.get("unknown") else f"- {gap['request']}")
        if st.button("Review remaining checks"):
            st.session_state.focus_check = next((gap.get("id") for gap in gaps if gap.get("id")), None)
            go_to_step(2)
    if len(available) == 1 and available[0]["id"] == "hold_for_inspection":
        st.session_state.selected_route = "hold_for_inspection"
        st.info("Send this item for inspection so staff can verify its condition.")
        if _step_actions().button("Review inspection order", type="primary"):
            st.session_state.pop(f"queue_ticket_{case['case_id']}", None)
            st.session_state.pop(f"open_saved_order_{case['case_id']}", None)
            go_to_step(5)
        return
    _valuation_summary(evaluation, case)
    if evaluation.get("recommended_route_id"):
        recommended = route_by_id(evaluation, evaluation["recommended_route_id"])
        st.success(f"Recommended: **{recommended['title']}** · {evaluation['recommendation_note']}")
    elif evaluation.get("recommendation_note"):
        st.info(evaluation["recommendation_note"])
    route_key = f"route_{st.session_state.epoch}_{product['article_id']}"
    st.session_state.recommended_route = evaluation.get("recommended_route_id")
    choice = route_picker(evaluation, "Choose an action for this item", route_key, preferred=st.session_state.selected_route)
    st.session_state.selected_route = choice
    chosen = route_by_id(evaluation, choice)
    if chosen and chosen["id"] != "hold_for_inspection" and chosen["revenue"] is not None:
        currency = evaluation["currency"]
        with st.expander(f"How the {chosen['title']} figures are worked out"):
            st.caption(f"{chosen.get('revenue_noun', 'Sale value')} {_money(currency, chosen['revenue'])} · {chosen['revenue_label']}")
            for line in chosen["breakdown"] or [{"label": "No processing cost", "amount": 0}]:
                st.caption(f"Cost · {line['label']} · {_money(currency, line['amount'])}")
            st.caption(f"Expected return {_money(currency, chosen['net'])} · after the "
                       f"{_money(currency, evaluation['buyback_credit'])} buyback "
                       f"{_money(currency, chosen['after_buyback'])}")
    st.caption("Prototype estimates from illustrative data, not IKEA records.", help=evaluation["assumption_note"])
    if chosen is None:
        st.caption("Select an action above to continue.")
    if _step_actions().button("Continue to hand off", type="primary", disabled=chosen is None or not chosen["eligible"]):
        st.session_state.pop(f"queue_ticket_{case['case_id']}", None)
        st.session_state.pop(f"open_saved_order_{case['case_id']}", None)
        go_to_step(5)


def _step_ticket(catalog: Catalog, store: TicketStore, case: dict, product: dict, order) -> None:
    """Hand off: confirm who takes the item over. The work itself happens in Team work orders."""
    with st.container(key="ticket_review"):
        st.header("Hand off")
        if st.session_state.flash:
            st.success(st.session_state.pop("flash"))
        result = last_inspection(order)
        if order and result and result["outcome"] == "passed" and order["status"] in ("reassessment", "draft"):
            _reassess_ticket(store, catalog, order, result)
        elif order and order["status"] not in ("draft", "reassessment"):
            _sent_summary(order, product)
        else:
            _ticket_preview(catalog, store, case, product, order)


def _ticket_preview(catalog, store, case, product, existing):
    evaluation = _evaluation(catalog, store, case, product)
    route = route_by_id(evaluation, st.session_state.selected_route)
    blocker = _ticket_blocker(route)
    if reopened_draft(existing):
        _fitting_history(catalog, existing, store.allocations(existing["ticket_id"]))
    if route is not None and not route["eligible"]:
        st.warning(route["reason"])
    if blocker:
        order_findings(st.session_state.defects, {p["label"]: p["digest"] for p in _ordered_photos()}, store, "blocked")
    if blocker and (not existing or existing["status"] == "draft"):
        target, reason, label = blocker
        st.info(reason)
        if _step_actions().button(label, type="primary"):
            go_to_step(target)
    if existing and existing["status"] != "draft":
        st.info(f"{existing['ticket_id']} is already {STATUS_LABELS[existing['status']]}.")
    elif blocker is None:
        snapshot = _snapshot(case, product)
        review = ticket_review(snapshot, catalog, evaluation, route["id"])
        _review_controls(catalog, store, existing, review, evaluation)


def _hold_handoff(order, product, packet):
    result = last_inspection(order)
    if result and result["outcome"] == "failed":
        st.warning(f"Inspection failed · item remains on hold. {result['note']}")
    else:
        st.info("Sent for inspection · awaiting result.")
    gaps = release_gaps(product, packet)
    if gaps:
        with st.expander(f"Outstanding release checks ({len(gaps)})", expanded=True):
            for gap in gaps:
                status = "Issue found" if gap.get("status") == "failed" else "Needs verification"
                st.write(f"{check_title(gap)} · {status}")
                st.caption(gap["request"])


def _queue_page(store, key, team, saved_status, saved_query):
    page_key = f"{key}_page"
    statuses = ["", *STATUS_LABELS]
    status = st.selectbox("Filter by status", statuses, index=statuses.index(saved_status), key=f"{key}_status",
                          format_func=lambda value: STATUS_LABELS.get(value, "All statuses"),
                          on_change=st.session_state.update, args=({page_key: 0},))
    query = st.text_input("Find by work order, item ID, department or staff account", value=saved_query, key=f"{key}_query",
                          on_change=st.session_state.update, args=({page_key: 0},)).strip()
    rows, total, page = store.ticket_page(st.session_state.get(page_key, 0), status=status, query=query, team=team)
    st.session_state[page_key] = page
    if total > 50:
        first = page * 50 + 1
        st.caption(f"Orders {first}–{first + len(rows) - 1} of {total}")
        bar = st.container(horizontal=True)
        bar.button("Previous", key=f"{key}_prev", disabled=page == 0,
                   on_click=st.session_state.update, args=({page_key: page - 1},))
        bar.button("Next", key=f"{key}_next", disabled=first + len(rows) - 1 >= total,
                   on_click=st.session_state.update, args=({page_key: page + 1},))
    return rows


def _order_parts(catalog, order, allocations):
    names = {p["part_id"]: p["name"] for p in catalog.parts_for(order["article_id"])}
    labels = {"reserved": "Reserved", "consumed": "Used", "released": "Returned to stock",
              "legacy_unreconciled": "Awaiting stock check"}
    st.table([{"Fitting": f"{names[row['part_id']]} · {row['part_id']}" if row["part_id"] in names else row["part_id"],
               "Qty": row["qty"], "Stock status": labels.get(row["state"], row["state"])}
              for row in allocations])


def _fitting_history(catalog, order, allocations):
    history = [row for row in allocations if row["state"] != "reserved"]
    if history:
        st.markdown("#### Fittings from earlier work")
        _order_parts(catalog, order, history)


def _fittings_summary(catalog, order, rows):
    names = {part["part_id"]: part["name"] for part in catalog.parts_for(order["article_id"])}
    return ", ".join(f"{row['qty']} × {names.get(row['part_id'], 'Fitting')} ({row['part_id']})" for row in rows)


def _stock_receipt(catalog, order):
    # Use the transition into the current terminal state, before any later reconciliation.
    status = order["status"]
    transition = None
    for event in reversed(order["history"]):
        if event.get("status") != status:
            break
        transition = event
    if transition is None or "inventory" not in transition:
        return
    if ledger := transition.get("stock_ledger_ref"):
        st.success(f"Recovered fittings recorded in the store stock ledger · {ledger}")
    closed = status == "closed"
    movement = "consumed" if closed else "released"
    fittings = [row for row in transition["inventory"] if row["state"] == movement]
    if fittings:
        label = "Recorded as used at completion: " if closed else "Returned to available stock on cancellation: "
        st.success(label + _fittings_summary(catalog, order, fittings))
        if closed:
            st.caption("These fittings were already reserved. Available stock stays the same at completion.")
    else:
        st.info("No fittings were reserved at completion." if closed else
                "No fittings were reserved when this order was cancelled.")


def _order_details(catalog, store, current_row, case=None, product=None):
    current = current_row["ticket_id"]
    holding = _inspection_hold(current_row)
    if holding:
        st.subheader(f"Inspection work order · {current}")
        st.write(_order_state(current_row))
    else:
        st.subheader(f"{current} · {current_row['case_id']}")
        st.write(_order_state(current_row))
    st.caption(f"Revision {current_row['revision']}")
    if not store.can_process_order(current_row["route_id"], st.session_state.staff_account):
        st.info(f"{team_for(current_row['route_id'])} handles receipt and progress for this order.")
        return
    saved = ticket_document_from_row(current_row)
    if saved.get("inspection_conclusions"):
        with st.expander("Inspection evidence at hand-off"):
            show_conclusions(saved["inspection_conclusions"])
    if current_row["status"] in ("approved", "inspection", "in_progress"):
        st.write(f"Destination · {team_for(current_row['route_id'])}")
        if current_row.get("received_by"):
            st.caption(f"Received by {current_row['received_by']} · {current_row['received_at']}")
        elif st.button("Confirm receipt", key=f"receive_{current}"):
            try:
                store.receive_order(current, st.session_state.staff_account, current_row["revision"])
            except ReviewConflict as exc:
                st.warning(str(exc))
            else:
                st.rerun()
        else:
            st.caption("Awaiting receipt")
    if any(event.get("employee") for event in current_row["history"]):
        with st.expander("Work order activity"):
            for event in reversed(current_row["history"]):
                if event.get("final_check"):
                    st.caption(f"Final repair check passed · {event['final_check']['employee']}")
                st.text(" · ".join(filter(None, (event["at"], event.get("employee") or event.get("inspector"),
                                                event.get("note")))))
    result = last_inspection(current_row)
    review = current_row.get("review") or {}
    inspecting_again = result and result["outcome"] == "passed" and current_row["status"] in ("reassessment", "draft")
    basis = approved_decision(current_row)
    if review.get("route") and review["route"]["id"] == current_row["route_id"] and not inspecting_again and not holding:
        with st.expander("Action figures and instructions"):
            order_summary(review["route"], review["currency"], _paid(review["inspection"]), basis)
    if basis:
        with st.expander(f"Decision at approval · revision {basis['revision']}"):
            if basis.get("selection_note"):
                st.text(basis["selection_note"])
            st.table([{"Action": item["title"],
                       "Decision": "Selected" if item["id"] == basis["selected_route_id"] else ("Available" if item["eligible"] else "Unavailable"),
                       "Estimate": _money(basis["currency"], item["net"]) if item["net"] is not None else "Not estimated",
                       "Reason": item["reason"]} for item in basis["routes"]])
    elif current_row["status"] in ("approved", "in_progress", "closed") and not holding:
        st.caption("This older order has no recorded comparison. The selected action is shown above.")
    transitions = store.next_statuses(current_row)
    allocations = store.allocations(current)
    if current_row["status"] in ("approved", "inspection", "in_progress") and not allocations:
        st.caption("Reserved on this order · None")
    if current_row["status"] in ("closed", "cancelled"):
        _stock_receipt(catalog, current_row)
    if _inspection_hold(current_row):
        _inspect_order(catalog, store, current_row, case, product)
    elif result and result["outcome"] == "passed" and current_row["status"] in ("reassessment", "draft"):
        _reassess_ticket(store, catalog, current_row, result)
    elif current_row["status"] == "draft":
        st.caption(f"Open item {current_row['case_id']} and finish Hand off to send this draft.")
    else:
        if result and result["outcome"] == "passed":
            _passed_inspection_summary(result, store, current)
        if current_row["status"] == "approved":
            st.success(f"Handed off to {team_for(current_row['route_id'])}. Start the work when you pick it up.")
        _update_order_status(store, current_row, transitions, allocations)
    if current_row["status"] in ("approved", "in_progress") and any(row["state"] in ("consumed", "released") for row in allocations):
        st.markdown("#### Reserved for this repair")
        reserved = [row for row in allocations if row["state"] == "reserved"]
        if reserved:
            _order_parts(catalog, current_row, reserved)
        else:
            st.caption("No new fittings reserved.")
        _fitting_history(catalog, current_row, allocations)
    elif allocations:
        st.markdown("#### Fitting history for this work order" if current_row["status"] == "closed" else
                    "#### Parts on this work order")
        _order_parts(catalog, current_row, allocations)
    if any(line["state"] == "legacy_unreconciled" for line in allocations):
        with st.form(f"reconcile_{current}_{current_row['revision']}"):
            unsettled = {line["id"]: line for line in allocations if line["state"] == "legacy_unreconciled"}
            allocation = st.selectbox("Historical allocation", list(unsettled),
                                      format_func=lambda k: f"{unsettled[k]['part_id']} × {unsettled[k]['qty']}")
            movement = st.selectbox("Historical allocation outcome", ["consumed", "released"], index=None)
            reviewer = st.text_input("Stock reviewer")
            evidence = st.text_input("Physical count or transaction reference")
            if st.form_submit_button("Reconcile historical allocation"):
                try:
                    store.reconcile_legacy_stock(current, allocation, movement, reviewer, evidence, current_row["revision"],
                                                 actor=st.session_state.staff_account)
                except ReviewConflict as exc:
                    st.warning(str(exc))
                else:
                    st.rerun()
    cancel = False
    if "cancelled" in transitions:
        with st.expander("Cancel work order"):
            reserved = [row for row in allocations if row["state"] == "reserved"]
            if reserved:
                st.write("Fittings to return to available stock: " + _fittings_summary(catalog, current_row, reserved))
            else:
                st.write("This order has no reserved fittings to return.")
            used = [row for row in allocations if row["state"] == "consumed"]
            if used:
                st.caption("Already used on earlier repairs: " + _fittings_summary(catalog, current_row, used))
            cancel = st.button(f"Cancel {current}", key=f"cancel_{current}_{current_row['revision']}")
    if cancel:
        try:
            store.update_status(current, "cancelled", expected_revision=current_row["revision"], actor=st.session_state.staff_account)
        except ReviewConflict as exc:
            st.warning(str(exc))
        else:
            st.session_state[f"open_saved_order_{current_row['case_id']}"] = current
            st.rerun()
    defects = saved["defects"]
    if result and result["outcome"] == "passed":
        earlier_photos = [d for d in result["evidence"]["defects"] if d.get("source") == "vision"]
        defects = [d for d in defects if d not in earlier_photos]
    if defects:
        order_findings(defects, review.get("inspection", {}).get("photos", {}), store, f"saved_{current}")
    if saved.get("buyer_disclosure"):
        st.write(f"**Saved buyer disclosure · {STATUS_LABELS[current_row['status']]} · revision {current_row['revision']}**")
        for key, line in saved["buyer_disclosure"]["statements"].items():
            st.text(line)
            ref = saved["buyer_disclosure"]["sources"].get(key, {})
            if ref.get("photo"):
                st.caption(f"{ref['photo']} · {ref['sha256'][:12]}")
        st.caption("Confirmed by " + (saved["buyer_disclosure"]["confirmed_by"] or "—"))
    saved_packet = (current_row["review"] or {}).get("inspection", {}).get("photo_evidence")
    if saved_packet:
        with st.expander(f"Photos and checks saved on {current}"):
            show_evidence(saved_packet, store, location="saved_order")
    if result:
        with st.expander("Inspection history"):
            for event in current_row["history"]:
                if "outcome" in event:
                    st.text(f"{event['at']} · {event['inspector']} · {event['outcome'].upper()} · {event['note']}")


def _inspect_order(catalog, store, ticket, case, product):
    packet = store.photo_evidence(ticket["case_id"])
    article = catalog.products_by_id.get(ticket["article_id"])
    gaps = release_gaps(article, packet) if article else []
    result = last_inspection(ticket)
    if result and result["outcome"] == "failed":
        st.warning(f"Previous inspection failed. {result['note']}")
    legacy_snapshot = None
    if not ticket["review"] and case and ticket["case_id"] == case["case_id"]:
        legacy_snapshot = _snapshot(case, product)
    if gaps:
        count = len(gaps)
        st.info(f"{count} check{'s' if count != 1 else ''} still need attention before this item can leave inspection.")
        for gap in gaps:
            st.write(f"- {check_title(gap)}" if gap.get("requirement") or gap.get("unknown") else f"- {gap['request']}")
    if case and ticket["case_id"] == case["case_id"]:
        if st.button("Open remaining checks" if gaps else "Review condition checks", key=f"manual_{ticket['ticket_id']}"):
            st.session_state.focus_check = next((gap.get("id") for gap in gaps if gap.get("id")), None)
            go_to_step(2)
    elif article and not packet:
        if st.button("Open item checks", key=f"checks_{ticket['ticket_id']}"):
            st.session_state.pending_case = ticket["case_id"]
            st.session_state.pending_case_step = 2
            st.session_state.pending_checks_first = True
            st.rerun()
    elif packet:
        with st.expander("Condition checks for this inspection", expanded=bool(gaps)):
            component = next((c for c in catalog.cases if c["case_id"] == ticket["case_id"]), ticket)
            ownership_form(store, catalog, component, packet, "queue")
            check_form(store, ticket["case_id"], packet, "queue")
            show_evidence(packet, store, location="current_inspection")
    _inspection_form(store, ticket, legacy_snapshot, packet, allow_pass=bool(article) and not gaps)


def _update_order_status(store, order, transitions, allocations):
    ticket_id = order["ticket_id"]
    revision = order["revision"]
    repair = order["route_id"] == "clean_and_repair"
    close_label = "Complete repair and close order" if repair else "Complete work and close order"
    target = None
    final_check = False
    ledger = ""
    harvest = order["route_id"] == "recover_parts"
    if harvest and order["status"] in ("approved", "in_progress"):
        ledger = st.text_input("Spare parts ledger entry", key=f"ledger_{ticket_id}",
                               help="Enter the store ledger reference after booking the actual recovered quantities.").strip()
    if order["status"] in ("approved", "in_progress"):
        reserved = sum(row["qty"] for row in allocations if row["state"] == "reserved")
        if reserved:
            st.caption(f"Closing this order records {reserved} reserved fitting{'s' if reserved != 1 else ''} as used.")
        final_check = repair and st.checkbox(
            "I inspected the repaired item and it passed the final check.",
            key=f"final_check_{ticket_id}_{revision}_{st.session_state.staff_account}",
        )
        block_close = (harvest and not ledger) or (repair and not final_check)
        if "in_progress" in transitions:
            if _step_actions().button("Start repair" if repair else "Start work", type="primary", key=f"start_{ticket_id}_{revision}"):
                target = "in_progress"
            # Work already carried out can still be closed directly.
            with st.expander("Work already finished?"):
                if st.button(close_label, disabled=block_close, key=f"finish_{ticket_id}_{revision}"):
                    target = "closed"
        elif "closed" in transitions:
            if _step_actions().button(close_label, disabled=block_close, type="primary", key=f"finish_{ticket_id}_{revision}"):
                target = "closed"
    elif "draft" in transitions:
        with st.expander("Reopen work order"):
            st.caption("Reopening starts a fresh fittings count. Only fittings requested for the new repair are reserved on approval.")
            if st.button("Reopen as draft", key=f"reopen_{ticket_id}_{revision}"):
                target = "draft"
    if target:
        try:
            store.update_status(ticket_id, target, note="Updated from the desk", expected_revision=revision,
                                actor=st.session_state.staff_account, stock_ledger_ref=ledger,
                                final_check=target == "closed" and final_check)
        except ReviewConflict as exc:
            st.warning(str(exc))
        else:
            st.session_state[f"open_saved_order_{order['case_id']}"] = ticket_id
            st.session_state.flash = f"{ticket_id} · {STATUS_LABELS[target]}."
            st.rerun()


def _inspection_form(store, ticket, legacy_snapshot, packet, *, allow_pass):
    st.markdown("#### Record inspection result")
    if allow_pass:
        st.info("Keep this item on hold until you record the inspection result. A pass opens the choice of recovery action.")
    else:
        st.caption("Keep waiting if you still need evidence. Record a failed inspection only if a physical check confirmed a problem.")
    with st.expander("Original reason for inspection"):
        st.write(ticket["condition_summary"])
        for action in ticket["actions"]:
            st.write(f"- {action}")
    if not ticket["review"]:
        st.caption("For this older work order, reopen the item and verify the original defects and checklist before passing it.")
    key = f"{ticket['ticket_id']}_{ticket['revision']}_{(packet or {}).get('revision', 0)}"
    with st.form(f"inspection_{key}"):
        findings = st.text_area("Inspection findings")
        options = ["failed", "passed"] if allow_pass else ["failed"]
        outcome = st.selectbox("Inspection outcome", options, index=None,
                               format_func={"failed": "Failed · keep on hold",
                                            "passed": "Passed · choose recovery action"}.get)
        submitted = st.form_submit_button("Record inspection result", type="primary")
    if submitted:
        try:
            store.record_inspection(ticket["ticket_id"], expected_revision=ticket["revision"],
                                    inspector=st.session_state.staff_account, findings=findings, outcome=outcome, actor=st.session_state.staff_account,
                                    verified_snapshot=legacy_snapshot,
                                    expected_evidence_revision=(packet or {}).get("revision", 0))
        except ReviewConflict as exc:
            st.warning(str(exc))
        else:
            message = "Choose a recovery action and save it for approval." if outcome == "passed" else "The item remains on hold."
            if outcome == "passed" and not st.session_state.get("historical_order"):
                st.session_state.step = 4
            st.session_state.flash = f"{ticket['ticket_id']} inspection {outcome}. {message}"
            st.rerun()


def _passed_inspection_summary(result, store, ticket_id):
    st.markdown("#### Physical inspection passed")
    st.write(result["note"])
    st.caption(f"Recorded by {result['inspector']} · {result['at']}")
    observations = [d for d in result["evidence"]["defects"] if d.get("source") == "vision"]
    if observations:
        with st.expander("Earlier AI photo observations"):
            order_findings(observations, result["evidence"].get("photos", {}), store, f"earlier_{ticket_id}")


def _reassess_ticket(store, catalog, ticket, result, *, choose=False):
    snapshot = dict(result["evidence"])
    valuation = st.session_state.get("valuation")
    if valuation_matches(snapshot, valuation):
        snapshot["valuation"] = valuation
    _passed_inspection_summary(result, store, ticket["ticket_id"])
    if snapshot["article_id"] not in catalog.products_by_id:
        st.warning("This product is missing from the catalogue. Ask your catalogue administrator to restore it before comparing actions.")
        return
    evaluation = store.evaluate(snapshot, catalog, result)
    key = f"reassess_{ticket['ticket_id']}_{ticket['revision']}"
    choice_key = key + "_choice"
    choice = st.session_state.get(choice_key, ticket["route_id"] if ticket["status"] == "draft" else None)
    historical = bool(st.session_state.get("historical_order"))
    if choose or historical:
        st.session_state.recommended_route = evaluation.get("recommended_route_id")
        choice = route_picker(evaluation, "Recovery action", key, preferred=choice)
        st.session_state[choice_key] = choice
        if not historical:
            if _step_actions().button("Continue to hand off", disabled=choice is None, type="primary"):
                st.session_state[f"open_saved_order_{ticket['case_id']}"] = ticket["ticket_id"]
                go_to_step(5)
            return
    if choice not in {r["id"] for r in evaluation["routes"] if r["eligible"]}:
        if not historical and st.button("Choose recovery action"):
            go_to_step(4)
        return
    review = ticket_review(snapshot, catalog, evaluation, choice)
    _review_controls(catalog, store, ticket, review, evaluation)


def _review_controls(catalog, store, existing, review, evaluation):
    """Hand-off sheet: where the item goes, what the team does, one button to send it."""
    ticket_id = existing["ticket_id"] if existing else None
    revision = existing["revision"] if existing else 0
    inspection = review["inspection"]
    route = review["route"]
    component = store.component(inspection["case_id"])
    changed = changed_item_photos(component, inspection.get("photos", {}))
    packet = inspection.get("photo_evidence")
    if packet and component and "intake_photos" in component:
        changed = sorted(set(changed) | set(changed_item_photos(component, packet["assessments"][-1]["photos"])))
    if changed:
        st.warning("Item photos changed. Review the latest photos: " + ", ".join(changed))
        if st.button("Review updated photos", type="primary"):
            st.session_state.loaded_case = None
            st.session_state.pending_case = inspection["case_id"]
            st.session_state.pending_case_step = 2
            st.rerun()
        return
    info = handoff(route["id"])
    currency = review["currency"]
    product = catalog.products_by_id.get(inspection["article_id"]) or {}

    # 1. Where the item goes
    with st.container(key="handoff_summary"):
        st.markdown(f"**{product.get('name') or inspection['article_id']}** → **{route['title']}** → **{info['team']}**")
        details = [f"{ticket_id} · saved draft, revision {revision}" if existing else ""]
        valuation = inspection.get("valuation")
        if valuation:
            details.append(evaluation.get("grade_label", valuation["grade"]))
            if has_seller(component or inspection):
                details.append(f"Buyback offer · {_money(currency, valuation['offer'])}")
            refund = valuation.get("refund_issued")
            if has_seller(component or inspection):
                details.append(f"refund card issued {refund['at'][:16].replace('T', ' ')}" if refund
                               else "refund card not issued yet")
        st.caption(" · ".join(filter(None, details)))
    source_case = component or next((c for c in catalog.cases if c["case_id"] == inspection["case_id"]), inspection)
    blocker = handoff_blocker(source_case, inspection, route["id"])
    if blocker:
        st.warning(blocker)
        if st.button("Confirm in Photos & condition", key="order_valuation_go"):
            st.session_state.step = 2
            st.rerun()

    # 2. What the receiving team does
    with st.container(key="handoff_task", border=True):
        st.markdown(f"**Task for {info['team']}**")
        for number, action in enumerate(route.get("actions") or [info["task"]], 1):
            st.write(f"{number}. {action}")
        reservations = route["parts_to_reserve"]
        st.caption("Fittings reserved when you send · " +
                   (", ".join(f"{part['qty']} × {part['name']}" for part in reservations) if reservations else "none"))
        st.caption(f"Done when · {info['done']}")
        st.caption(f"Next · {info['next']}")

    # 3. The customer document for this action, if any
    if route["id"] == "sell_without_repair":
        _buyer_label(review, existing, evaluation)
    elif route["id"] == "clean_and_repair":
        st.caption("The buyer label is written after the repair passes its final check.")
    elif route["id"] == "hold_for_inspection":
        st.caption("No customer document until the inspection is complete. No fittings are reserved.")

    # 4. Figures and reasons, on request
    with st.expander("Figures and reasons"):
        order_figures(route, currency, inspection.get("buyback_credit") if not inspection.get("valuation")
                      else inspection["valuation"]["offer"], evaluation)
        show_conclusions(review.get("inspection_conclusions"))
        order_findings(inspection.get("defects", []), inspection.get("photos", {}), store, "review")
        if inspection.get("photo_evidence"):
            show_evidence(inspection["photo_evidence"], store)
        st.caption("Catalogue fittings list · " + review.get("fittings_list", "unknown"))
        for claim in inspection.get("seller_claims", []):
            st.write("Customer notes (unverified)", claim)

    # 5. One action
    first_save = (reopened := reopened_draft(existing)) is not None and not reopened[1]
    stale = existing is not None and (first_save or existing["review"] != review)
    awaiting_route = existing is not None and existing["status"] == "reassessment"
    changed = stale and existing["review"] is not None and not first_save and not awaiting_route
    if changed:
        st.info("Changed since the saved draft. Sending saves these changes first.")
        st.table(review_changes(existing["review"], review))
    elif first_save:
        st.info("This reopened order has a new fittings count. Sending saves it as a new revision first.")
    comparison = decision_comparison(evaluation)
    content = json.dumps([ticket_id, revision, review, comparison], sort_keys=True).encode()
    token = hashlib.sha256(content).hexdigest()
    selection_note = ""
    if evaluation.get("recommended_route_id") and route["id"] != evaluation["recommended_route_id"]:
        selection_note = buffered_text(inspection["case_id"], "reason_" + route["id"], "Reason for choosing this action (optional)")
    ready = disclosure_ready(review) and not blocker
    actions = _step_actions()
    send_label = "Update and send" if (stale or awaiting_route) else info["button"]
    send = actions.button(send_label, type="primary", disabled=not ready, key=f"approve_{token}")
    save = actions.button("Save draft", key=f"save_{token}")
    if save or send:
        try:
            if not inspection.get("photo_evidence"):
                for photo in st.session_state.photos.values():
                    if inspection.get("photos", {}).get(photo["label"]) == photo["digest"]:
                        store.archive_photo(photo["bytes"])
            actor = st.session_state.staff_account
            expected_progress = st.session_state.work_baseline if component and component.get("registered_by") == actor else None
            if send and (stale or awaiting_route):
                draft = store.write_review(review, ticket_id=ticket_id, expected_revision=revision, actor=actor,
                                           expected_comparison=comparison, selection_note=selection_note, expected_progress=expected_progress)
                ticket_id, revision = draft["ticket_id"], draft["revision"]
            saved = store.write_review(review, ticket_id=ticket_id, expected_revision=revision, approve=send,
                                       actor=actor, expected_comparison=comparison,
                                       selection_note=selection_note, expected_progress=expected_progress)
        except ReviewConflict as exc:
            st.warning(str(exc))
        else:
            if not existing and not send:
                st.session_state.assessment_cycle = (saved["ticket_id"], None)
            st.session_state[f"open_saved_order_{st.session_state.loaded_case}"] = saved["ticket_id"]
            st.session_state.step = 5
            reserved = sum(r["qty"] for r in store.allocations(saved["ticket_id"]) if r["state"] == "reserved")
            where = f"Sent to {info['team']}" if send else "Draft saved"
            st.session_state.flash = (f"{where} · {saved['ticket_id']} · revision {saved['revision']} · "
                                      f"{reserved} fitting{'s' if reserved != 1 else ''} reserved.")
            st.rerun()


def _valuation_summary(evaluation, case):
    """Grade and buyback shown once above the actions, since they are the same for every action."""
    currency = evaluation["currency"]
    confirmed = _valuation_confirmed()
    label = evaluation.get("grade_label") or evaluation["grade"]
    with st.container(key="valuation_summary", border=True):
        grade_col, offer_col = st.columns(2)
        with grade_col:
            st.caption("Condition grade")
            st.markdown(f"**{label}**")
            st.caption("Confirmed by staff" if confirmed else "Suggested from the findings · not confirmed yet")
        if has_seller(case):
            offer_col.caption("Buyback offer")
            amount = _money(currency, evaluation["buyback_credit"])
            offer_col.markdown(f"**{amount}** · reference" if evaluation.get("buyback_source") == "reference" else f"**{amount}**")
            offer_col.caption("Paid once. The same for every action, so it does not change the ranking.")
        if not confirmed:
            if st.button("Confirm in Photos & condition", key="valuation_go"):
                st.session_state.step = 2
                st.rerun()


def _sent_summary(order, product):
    """After the hand-off the desk only shows where the item went."""
    info = handoff(order["route_id"])
    with st.container(key="handoff_sent", border=True):
        st.markdown(f"**{product['name'] if product else order['article_id']}** → **{order['route_title']}** → **{info['team']}**")
        st.write(_order_state(order))
        st.caption(f"{order['ticket_id']} · revision {order['revision']}")
        st.caption(f"Task · {info['task']}")
        st.caption(f"Done when · {info['done']}")
        st.caption(f"Next · {info['next']}")
    if _step_actions().button("Open in Team work orders", type="primary", key=f"team_open_{order['ticket_id']}"):
        _go_team_order(order["ticket_id"])


def _go_team_order(ticket_id):
    open_workspace("orders")
    st.session_state.update(team_queue_defaults=("", "", ""), team_queue_page=0)
    st.session_state.team_order = ticket_id
    st.rerun()


def _team_orders(catalog, store, cases):
    """Receiving teams pick up and finish the work handed off from the desk."""
    st.header("Team work orders")
    if notice := st.session_state.pop("flash", None):
        st.success(notice)
    current = st.session_state.get("team_order")
    if not current:
        _team_queue(store)
        return
    st.button("Back to work orders", on_click=st.session_state.update, args=({"team_order": None},))
    order = store.get(current)
    if not order:
        st.info("This work order is unavailable.")
        return
    known_item = order["article_id"] in catalog.products_by_id and (
        any(c["case_id"] == order["case_id"] for c in cases) or store.component(order["case_id"]) is not None)
    info = handoff(order["route_id"])
    if not known_item:
        st.caption(f"Article number {order['article_id']} · Item outside the current catalogue")
    with st.container(key="team_task", border=True):
        st.markdown(f"**{info['team']}** · {order['route_title']}")
        st.caption(f"Task · {info['task']}")
        st.caption(f"Done when · {info['done']}")
        st.caption(f"Next · {info['next']}")
    result = last_inspection(order)
    if order["status"] == "draft" or (order["status"] == "reassessment") or (
            result and result["outcome"] == "passed" and order["status"] in ("reassessment", "draft")):
        waiting = "choose a new action" if order["status"] == "reassessment" or result else "finish the hand-off"
        st.info(f"This order is waiting at the desk. Open the item to {waiting}.")
        if known_item and st.button("Open item", type="primary", key=f"team_item_{current}"):
            st.session_state.pending_case = order["case_id"]
            st.session_state.pending_case_step = 4 if waiting == "choose a new action" else 5
            st.session_state[f"open_saved_order_{order['case_id']}"] = current
            st.rerun()
        return
    if known_item and order["case_id"] not in {c["case_id"] for c in catalog.cases}:
        catalog.cases.extend(store.workspace_components(order["case_id"]))
    _order_details(catalog, store, order)


def _team_queue(store):
    st.caption("Pick your team to see the work handed to it. Open an order to record progress.")
    saved_team, saved_status, saved_query = st.session_state.get("team_queue_defaults", ("", "", ""))
    teams = ["", *TEAMS]
    team = st.selectbox("Receiving team", teams, index=teams.index(saved_team), key="team_filter",
                        on_change=st.session_state.update, args=({"team_queue_page": 0},),
                        format_func=lambda value: value or "All teams")
    tickets = _queue_page(store, "team_queue", team, saved_status, saved_query)
    if not tickets:
        st.write("No matching work orders.")
        return
    with st.container(key="team_order_list"):
        for ticket in tickets:
            tid = ticket["ticket_id"]
            label = f"{tid} · {_order_state(ticket)}"
            st.button(label, key="pick_" + tid, width="stretch", on_click=st.session_state.update,
                      args=({"team_order": tid, "team_queue_defaults": (
                          team, st.session_state.team_queue_status, st.session_state.team_queue_query)},),
                      help=ticket["case_id"])
            destination = "Desk" if ticket["status"] == "reassessment" else team_for(ticket["route_id"])
            details = [ticket["case_id"], destination, ticket.get("department"), ticket.get("received_by")]
            if ticket["expected_return"] is not None and ticket["route_id"] != "hold_for_inspection":
                details.append("Expected return " + _money(ticket["currency"], ticket["expected_return"]))
            st.caption(" · ".join(filter(None, details)))


def _buyer_label(review, existing, evaluation):
    """Buyer label for an As-Is sale, written from the verified findings."""
    inspection = review["inspection"]
    route = review["route"]
    currency = review["currency"]
    saved = (existing or {}).get("review") or {}
    same_evidence = saved.get("inspection") == inspection and saved.get("route", {}).get("id") == route["id"]
    prior = (saved.get("buyer_disclosure") or {}).get("statements", {}) if same_evidence else {}
    items = subjects(inspection)
    lines = {key: prior.get(key, item["text"]) for key, item in items.items()}
    with st.container(key="buyer_label", border=True):
        st.markdown("**Buyer label**")
        grade = evaluation.get("grade_label") if evaluation else None
        facts = [f"Condition · {grade}" if grade else "", f"Price · {_money(currency, route.get('revenue'))}"]
        st.caption(" · ".join(filter(None, facts)))
        if lines:
            for text in lines.values():
                st.write(f"- {text}")
        else:
            st.write("No defects recorded.")
        st.caption("Written from the verified findings. Your name and the time are recorded when you send it.")
        if items:
            with st.expander("Edit wording"):
                for key, item in items.items():
                    lines[key] = buffered_text(inspection["case_id"], "buyer_" + key, item["text"], default=lines[key]).strip()
    if disclosure_required(review):
        review["buyer_disclosure"] = dict(statements=lines, confirmed_by=st.session_state.get("staff_account", ""))
    if any(not text for text in lines.values()):
        st.error("Every buyer statement needs wording.")


def _paid(inspection: dict):
    valuation = inspection.get("valuation") or {}
    return valuation["offer"] if valuation.get("offer") is not None else inspection.get("buyback_credit")
