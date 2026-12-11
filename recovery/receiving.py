"""The unselected staff desk and its single-item receiving flow."""
from collections import Counter
import hashlib
import uuid
from pathlib import Path

import streamlit as st

from recovery.handoff import ORIGINS
from recovery.evidence import release_gaps
from recovery.intake_ui import normalize_article
from recovery.photo_match import photo_candidates
from recovery.presentation import reference_thumbnail, zoom_image
from recovery.ready_gallery import current_item, short_id
from recovery.review import ReviewConflict, inspection_hold, order_state
from recovery.scanning import article_from_label, scan_label
from recovery.workflow import STEP_TITLES, next_assessment_task, restored_step


def open_workspace(view):
    st.session_state.workspace_view = view
    st.session_state.pop("team_order", None)
    st.session_state.loaded_case = None
    for key in ("receipt_request", "match_result", "pending_case", "pending_case_step", "historical_order"):
        st.session_state.pop(key, None)


def open_registration(case_id, step, ticket_id=None, focus_checks=False):
    st.session_state.pending_checks_first = focus_checks
    if ticket_id:
        st.session_state[f"open_saved_order_{case_id}"] = ticket_id
    st.session_state.pending_case = case_id
    st.session_state.pending_case_step = step


def registrations(catalog, store, *, home):
    employee = st.session_state.staff_account
    st.html(Path(__file__).with_name("ready-gallery.css"))
    if home:
        with st.container(horizontal=True, vertical_alignment="center", key="home_heading"):
            st.title("Workbench")
            st.button("Scan new item", type="primary", icon=":material/barcode_scanner:",
                      on_click=open_workspace, args=("scan",))
        ready_limit = st.session_state.get("ready_limit", 16)
        ready, total = store.staff_page(employee, catalog.products_by_id, scope="ready", size=ready_limit)
        st.subheader(f"Continue working ({total})")
        if not ready:
            st.caption("Nothing needs your action right now.")
        tags = Counter(short_id(item) for item, _, _ in ready)
        for item, order, packet in ready:
            product = catalog.product(item["article_id"])
            target, action = _next_task(item, order, packet, product)
            tag = short_id(item)
            identifier = tag if tags[tag] == 1 else item["case_id"]
            current_item(catalog, item, order, product, target, action, open_registration,
                         identifier=identifier)
        if total > len(ready):
            st.button(f"Show more items ({total - len(ready)} remaining)", key="more_ready",
                      on_click=st.session_state.update, args=({"ready_limit": ready_limit + 16},))
        st.button("View all my items", icon=":material/folder_open:", on_click=_open_all_items)
        waiting_limit = st.session_state.get("waiting_limit", 3)
        waiting, count = store.staff_page(employee, catalog.products_by_id, scope="waiting", size=waiting_limit)
        st.subheader(f"Awaiting inspection ({count})")
        if waiting:
            _registration_rows(catalog, waiting)
            if count > len(waiting):
                st.button(f"Show more awaiting inspection ({count - len(waiting)} remaining)", key="more_waiting",
                          on_click=st.session_state.update, args=({"waiting_limit": waiting_limit + 10},))
        else:
            st.caption("No items waiting for inspection.")
    else:
        st.title("My items")
        _item_list(catalog, store, employee)


def _open_all_items():
    st.session_state.pop("item_list_position", None)
    open_workspace("history")


def _item_list(catalog, store, employee):
    previous = st.session_state.get("item_list_position", {})
    scopes = ["All items", "To continue"]
    with st.container(key="item_filters"):
        filters, search = st.columns([1, 2], vertical_alignment="bottom")
        scope = filters.radio("Show registrations", scopes, index=scopes.index(previous.get("scope", scopes[0])),
                              horizontal=True, key="item_scope")
        query = search.text_input("Find a registration", value=previous.get("query", ""), key="item_query",
                                  placeholder="Product, item ID or article number")
    page_key = "item_list_page"
    changed = (scope, query) != (previous.get("scope"), previous.get("query"))
    if changed or page_key not in st.session_state:
        st.session_state[page_key] = 1 if changed else previous.get("page", 1)
    page = st.session_state[page_key]
    rows, total = store.staff_page(employee, catalog.products_by_id, scope="all" if scope == scopes[0] else "open",
                                   query=query, page=page - 1)
    pages = max(1, (total + 9) // 10)
    page = min(page, pages)
    st.session_state[page_key] = page
    st.session_state.item_list_position = dict(scope=scope, query=query, page=page)
    if rows:
        _registration_rows(catalog, rows)
        if pages > 1:
            st.selectbox("Page", range(1, pages + 1), key=page_key)
    else:
        st.caption("No matching registrations." if query.strip() else "No items in this view.")


def _next_task(item, order, packet, product):
    if order:
        if order["status"] == "reassessment":
            return 4, "Choose recovery action"
        return 5, "Review draft order" if order["status"] == "draft" else "Open work order"
    progress = item.get("progress", {})
    matched = progress.get("matched", item.get("identity_confirmed"))
    if matched and not progress.get("ai_draft") and progress.get("step") == 3 and not progress.get("confirmed"):
        return 3, "Continue fitting count"
    return next_assessment_task(product, packet, matched=matched, counted=progress.get("confirmed"),
                                draft=progress.get("ai_draft"))


def _registration_rows(catalog, rows):
    tags = [short_id(item) for item, _, _ in rows]
    with st.container(key="registration_rows"):
        for (item, order, packet), tag in zip(rows, tags):
            case_id = item["case_id"]
            product = catalog.product(item["article_id"])
            step = 5 if order else restored_step(item.get("progress", {}).get("step", 2))
            with st.container(key="item_row_" + case_id):
                identity, progress, control = st.columns([1.35, 1, .8], gap="small", vertical_alignment="center")
                identity.markdown(f"**{product['name']}**")
                identifier = case_id if tags.count(tag) > 1 else tag
                identity.caption(f"{identifier} · {item['article_id']}", help=f"{case_id} · Registered {item['registered_at'][:16].replace('T', ' ')} UTC")
                if order:
                    progress.write(order_state(order))
                    if inspection_hold(order):
                        count = len(release_gaps(product, packet))
                        progress.caption(f"Checks remaining · {count}" if count else "Ready to record inspection outcome")
                else:
                    progress.write(STEP_TITLES[step])
                    _, action = _next_task(item, order, packet, product)
                    if action != STEP_TITLES[step]:
                        progress.caption(f"Next · {action}")
                control.button("Open work order" if order else "Resume", key="resume_" + case_id,
                               on_click=open_registration, args=(case_id, step, order["ticket_id"] if order else None))


def receiving_home(catalog, store):
    with st.container(key="receiving_home"):
        st.header("Identify furniture")
        request = st.session_state.setdefault("receipt_request", "IN-" + uuid.uuid4().hex[:12])
        body = st.container(key="receiving_body")
        with body.container(key="receiving_entry"):
            article, raw = _identify(catalog, request)
        if not article:
            return
        product = catalog.product(article)
        with body.container(key="receiving_result", border=True):
            st.subheader(product["name"])
            st.write(product.get("variant", ""))
            st.caption("Article number " + article)
            image = catalog.root / (product.get("image") or "")
            if raw:
                supplied, reference = st.columns(2)
                zoom_image(raw, "Your furniture photo", preview=reference_thumbnail(raw), container=supplied)
            else:
                reference = st
            if image.is_file():
                zoom_image(image, "Catalogue reference", width=180, container=reference)
            photo_key = st.session_state.match_result[0] if raw else "label"
            origin = st.radio("Item source", list(ORIGINS), index=None, format_func=ORIGINS.get, horizontal=True, key=f"source_{request}")
            if st.button("Confirm match", type="primary", disabled=origin is None, key=f"confirm_{request}_{article}_{photo_key}"):
                try:
                    items = store.receive([article], "", intake_id=request, confirmed=True, match_photo=raw,
                                          registered_by=st.session_state.staff_account, origin=origin)
                except ReviewConflict as error:
                    st.error(str(error))
                    return
                st.session_state.last_intake = items[0]["intake_id"]
                st.session_state.pending_case = items[0]["case_id"]
                st.session_state.pending_identity = True
                st.session_state.pending_case_step = 2
                st.session_state.pop("receipt_request", None)
                st.session_state.pop("match_result", None)
                st.rerun()


def _identify(catalog, request):
    mode = st.radio("Identification method", ["Label or article number", "Furniture photo"],
                    horizontal=True, key="method_" + request)
    raw = None
    article = None
    if mode == "Label or article number":
        key = "number_" + request
        scanned, number = scan_label("scan_" + request)
        if scanned:
            st.session_state[key] = number or ""
            if not number:
                st.warning("Label unreadable. Type the printed article number or use a furniture photo.")
        entered = st.text_input("Article number", placeholder="202.758.14", key=key)
        number = article_from_label(entered) or normalize_article(entered)
        if number in catalog.products_by_id:
            article = number
        elif number:
            st.info("No catalogue match. Check the number or use a furniture photo.")
    else:
        source = st.radio("Photo source", ["Choose from album", "Take a photo"], horizontal=True)
        photo = (st.camera_input("Photograph the furniture", key="match_cam_" + request)
                 if source == "Take a photo" else st.file_uploader("Furniture photo", type=["png","jpg","jpeg","webp"],
                                                                  key="match_file_" + request))
        if photo:
            raw = photo.getvalue()
            digest = hashlib.sha256(raw).hexdigest()
            result = st.session_state.get("match_result")
            if not result or result[0] != digest:
                if not reference_thumbnail(raw):
                    st.warning("This photo could not be read. Choose another image.")
                    return None, None
                with st.spinner("Finding catalogue matches…"):
                    ids, method = photo_candidates(raw, catalog)
                result = (digest, ids, method)
                st.session_state.match_result = result
            _, ids, method = result
            st.caption(method)
            if len(ids) > 1:
                st.info("Compare the configuration and dimensions below with the item. If the variants still look alike, use the printed article number.")
            if ids:
                article = st.radio("Suggested products", [*ids, None], index=None,
                                   format_func=lambda i: _product_label(catalog.product(i)) if i else "None of these",
                                   key=f"matches_{request}_{digest}")
            if article is None:
                query = st.text_input("Search the catalogue", placeholder="Product name or article number",
                                      key=f"lookup_{request}_{digest}").strip()
                if query:
                    number = normalize_article(query)
                    matches = [catalog.product(number)] if number in catalog.products_by_id else catalog.search(query)
                    if matches:
                        article = st.radio("Catalogue search results", [p["article_id"] for p in matches],
                                           format_func=lambda i: _product_label(catalog.product(i)), index=None,
                                           key=f"search_result_{request}_{digest}_{query}")
                    else:
                        st.caption("No catalogue match for this search.")
    return article, raw


def _product_label(product):
    return f"{product['name']} · {product.get('variant', '')} · {product['article_id']}"
