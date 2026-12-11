"""Compact product reference and next action on the staff workbench."""
import streamlit as st

from recovery.presentation import reference_thumbnail
from recovery.review import order_state


def short_id(item):
    receipt, _, component = item["case_id"].rpartition("-")
    return f"{receipt[-4:].upper()} · {component}" if receipt else item["case_id"]


def current_item(catalog, item, order, product, target, action, open_registration, *, identifier):
    case_id = item["case_id"]
    caption = f'{identifier} · {product.get("variant") or item["article_id"]}'
    with st.container(key="ready_card_" + case_id, border=True):
        photo, details = st.columns([1, 4], gap="medium", vertical_alignment="center")
        image = catalog.root / (product.get("image") or "")
        thumb = reference_thumbnail(image.read_bytes()) if image.is_file() else None
        if thumb:
            photo.image(thumb, caption="Catalogue reference", width="stretch")
        else:
            photo.caption("Catalogue photo unavailable")
        details.subheader(product["name"])
        details.caption(caption)
        if order:
            details.write(order_state(order))
        details.button(action, type="primary", key="resume_" + case_id,
                       on_click=open_registration,
                       args=(case_id, target, order["ticket_id"] if order and target == 5 else None,
                             target == 2 and not item.get("progress", {}).get("ai_draft")))
