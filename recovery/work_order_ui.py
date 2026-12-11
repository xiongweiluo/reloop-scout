"""Read-only decision summary and supporting observations for the work order."""
from html import escape

import streamlit as st

from recovery.photo_review_ui import finding_groups
from recovery.presentation import reference_thumbnail, zoom_image
from recovery.schemas import normalize_defect


def selection_reason(route, evaluation):
    reason = route.get("reason", "")
    if not evaluation:
        return reason
    eligible = [r for r in evaluation["routes"] if r["eligible"]]
    if route["id"] == "recycle":
        reuse = [r for r in evaluation["routes"] if r["id"] in ("sell_without_repair", "clean_and_repair")]
        limits = [f"{r['title']} is unavailable: {r['reason']}" for r in reuse if not r["eligible"]]
        reason = " ".join([reason, *limits])
    if len(eligible) == 1:
        return f"{reason} This is the only eligible action."
    best = next((r for r in eligible if r["id"] == evaluation["recommended_route_id"]), None)
    if not best:
        return f"{reason} Some eligible actions have no estimate, so their expected returns cannot all be compared."
    if evaluation.get("recommendation_basis") == "diagnosis":
        return reason if route["id"] == best["id"] else f"{reason} The suggested next step is {best['title'].lower()} to assess the functional fault."
    if evaluation.get("recommendation_basis") == "before_credit":
        return f"{reason} {best['title']} has the highest estimated return before buyback credit. Record the credit to calculate net return."
    if best["net"] is None:
        return reason if route["id"] == best["id"] else f"{reason} Suggested action: {best['title'].lower()}."
    if route["id"] == best["id"]:
        return f"{reason} {evaluation.get('recommendation_note') or 'This is the recommended action.'}"
    if route["net"] is None:
        return f"{reason} No estimate is available to compare with {best['title']}."
    if route["net"] >= best["net"]:
        return (f"{reason} You selected this action. {best['title']} was recommended because the expected returns "
                "are close and it comes first in the reuse order.")
    return (f"{reason} You selected this action. {best['title']} has a higher expected return "
            f"({evaluation['currency']} {best['net']:,.2f}).")


def order_summary(route, currency, credit, evaluation=None):
    st.subheader(route["title"])
    actions = route.get("actions", [])
    if len(actions) == 1:
        st.write(actions[0])
    elif actions:
        st.write(actions[0])
        with st.expander("All work instructions"):
            for number, action in enumerate(actions, 1):
                st.write(f"{number}. {action}")
    order_figures(route, currency, credit, evaluation)


def order_figures(route, currency, credit, evaluation=None):
    reason = selection_reason(route, evaluation)
    if reason:
        st.markdown("#### Why this action")
        st.write(reason)
    if route["id"] == "hold_for_inspection":
        st.caption("The recovery estimate will be available after inspection and action selection.")
        return
    net = route.get("net")
    after = route.get("after_buyback")
    if "after_buyback" not in route:
        # Historical orders stored the return after deducting buyback in net.
        after = net
        revenue, cost = route.get("revenue"), route.get("cost")
        net = None if revenue is None or cost is None else round(revenue - cost, 2)
    figures = [("Sale value", route.get("revenue")), ("Processing cost", route.get("cost")),
               ("Expected return", net), ("Buyback offer", credit),
               ("Result after buyback", after)]
    cells = []
    for label, amount in figures:
        if amount is None:
            value = "Not estimated"
        else:
            value = ("− " if amount < 0 else "") + f"{currency} {abs(amount):,.2f}"
        cells.append(f"<div><dt>{escape(label)}</dt><dd>{escape(value)}</dd></div>")
    if route.get("revenue_label"):
        st.caption(route["revenue_label"])
    tone = "net-cost" if after is not None and after < 0 else "net-result"
    st.html(f'<dl class="order-estimate {tone}">' + "".join(cells) + "</dl>")


@st.dialog("Finding details", width="medium")
def finding_details(findings, photo_refs, store):
    finding = findings[0]
    st.subheader(f"{finding['type'].capitalize()} · {finding['location']}")
    if finding["note"]:
        st.write(finding["note"])
    for entry in findings:
        ref = entry.get("evidence_ref") or {}
        label = entry["photo_label"] or ref.get("label")
        digest = ref.get("sha256") or photo_refs.get(label)
        source = "AI photo observation" if entry["source"] == "vision" else "Staff observation"
        with st.container(border=True):
            st.write(f"**{label or 'Source photo'}** · {source}")
            if entry["confidence"] is not None:
                st.write(f"Model confidence · {entry['confidence']:.0%}")
            if ref.get("assessment") is not None:
                st.caption(f"Assessment {ref['assessment']}")
            if digest:
                raw = store.archived_photo(digest)
                if raw is None:
                    live = st.session_state.get("photos", {}).get(label, {})
                    raw = live.get("bytes") if live.get("digest") == digest else None
                if raw and (preview := reference_thumbnail(raw)):
                    zoom_image(raw, label or "Source photo", preview=preview)
                else:
                    st.caption("Source image unavailable.")
                st.caption(f"Photo reference · {digest}")
            for name, attachment in entry.get("supporting_photos", {}).items():
                if attachment != digest and (raw := store.archived_photo(attachment)):
                    zoom_image(raw, name)


def show_conclusions(summary):
    if not summary:
        return
    for key, title, empty in (("confirmed", "Confirmed by staff", "No staff confirmation recorded."),
                              ("pending", "Still to verify", "No outstanding checks recorded.")):
        st.markdown("#### " + title)
        if summary[key]:
            for line in summary[key]:
                st.text(line)
        else:
            st.caption(empty)


def order_findings(defects, photo_refs, store, key):
    photos, staff = [], []
    for raw in defects:
        entry = normalize_defect(raw)
        if entry["source"] == "vision" or entry.get("supporting_photos") or entry["photo_label"] or (entry.get("evidence_ref") or {}).get("sha256"):
            photos.append(entry)
        else:
            staff.append(entry)
    if photos:
        st.markdown("#### Photo findings")
        st.caption("Photo observations describe visible evidence. Physical check results are recorded separately.")
        for group in finding_groups(photos):
            finding = photos[group[0]]
            with st.container(border=True):
                st.write(f"**{finding['type'].capitalize()}** · {finding['location']}")
                origins = dict.fromkeys("AI photo observation" if photos[i]["source"] == "vision" else "Staff observation"
                                        for i in group)
                st.caption(" · ".join(origins))
                if finding["note"]:
                    st.write(finding["note"])
                if st.button("View details", key=f"finding_detail_{key}_{group[0]}"):
                    finding_details([photos[i] for i in group], photo_refs, store)
    if staff:
        st.markdown("#### Staff observations")
        for entry in staff:
            st.write(f"**{entry['type'].capitalize()}** · {entry['location']}")
            if entry["note"]:
                st.write(entry["note"])
