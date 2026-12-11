"""Visual shell for the staff desk and participant workspaces."""
import base64
import hashlib
from html import escape
import json
from io import BytesIO
from pathlib import Path

from recovery.catalog import Catalog

import streamlit as st
from streamlit import runtime
from PIL import Image, ImageOps


def entry_widget_key(case_id, name):
    if name.startswith("buyer_"):
        return f"buyer_{case_id}_{name[5:]}"
    return f"entry_{case_id}_{name}"


def buffered_text(case_id, name, label, *, multiline=False, default="", **kwargs):
    """Retain staff wording when Streamlit unmounts a step or refreshes evidence."""
    buffers = st.session_state.setdefault("entry_buffers", {})
    key = entry_widget_key(case_id, name)
    if key not in st.session_state:
        st.session_state[key] = buffers.get(name, default)
    widget = st.text_area if multiline else st.text_input
    text = widget(label, key=key, **kwargs)
    if text != default or name in buffers:
        buffers[name] = text
    return text


@st.cache_data(show_spinner=False)
def _font_face():
    font = Path(__file__).with_name("fonts") / "inter-latin-wght-normal.woff2"
    encoded = base64.b64encode(font.read_bytes()).decode("ascii")
    return ("@font-face{font-family:Desk Inter;font-style:normal;font-weight:100 900;"
            f"font-display:swap;src:url(data:font/woff2;base64,{encoded}) format('woff2')}}")


def theme():
    css = Path(__file__).with_name("desk.css").read_text(encoding="utf-8")
    viewer = Path(__file__).with_name("image-viewer.js").read_text(encoding="utf-8")
    st.html(f'<span class="desk-viewer-init" hidden></span><style>{_font_face()}{css}</style>'
            f"<script>{viewer}</script>", unsafe_allow_javascript=True)


def focus_new_step(case_id, step, order_stage=None):
    location = (case_id, step, order_stage)
    previous = st.session_state.get("displayed_location")
    st.session_state.displayed_location = location
    if previous is None or previous == location:
        return
    # Streamlit reruns in place. Move focus on a page or work order transition.
    st.html(f"""
        <span class="desk-step-entry" data-location="{hash(location)}" hidden></span>
        <script>
          (() => {{
            const heading = document.querySelector('.st-key-task_surface :is(h2,h3)');
            if (!heading) return;
            heading.tabIndex = -1;
            heading.focus({{preventScroll: true}});
            const bounds = heading.getBoundingClientRect();
            if (bounds.top < 0 || bounds.bottom > window.innerHeight) {{
              heading.scrollIntoView({{block: 'start', behavior: 'instant'}});
            }}
          }})();
        </script>
    """, unsafe_allow_javascript=True)


def answer_draft(label, attempt, receipt):
    """Keep an unsubmitted answer when its widget leaves the workspace."""
    key = "answer_" + receipt
    if key not in st.session_state:
        st.session_state[key] = attempt.get("draft", "")
    value = st.text_area(label, key=key)
    attempt["draft"] = value
    return value


def case_label(catalog: Catalog, case: dict) -> str:
    try:
        name = catalog.product(case["article_id"])["name"]
    except KeyError:
        name = case["article_id"]
    return f"{case['case_id']} · {name}"


def case_banner(case, product, status, tone):
    product = product or {}
    fields = [f"Article number {product['article_id']}" if product.get("article_id") else "", case.get("store")]
    meta = " · ".join(escape(str(value)) for value in fields if value)
    variant = escape(product.get("variant") or "")
    st.markdown(
        '<header class="desk-banner"><div class="desk-heading">'
        f'<h1>{escape(product.get("name") or case["case_id"])}</h1>'
        f'<div>{variant}</div><small>{meta}</small></div>'
        f'<span class="desk-status {tone}">{escape(status)}</span></header>',
        unsafe_allow_html=True,
    )


def route_picker(evaluation, label, key, preferred=None):
    """Actions in circular order. Each caption shows sale value - costs = expected return."""
    currency = evaluation["currency"]

    def money(value):
        if value is None:
            return "—"
        return ("− " if value < -0.004 else "") + f"{currency} {abs(value):,.2f}"

    eligible = [route for route in evaluation["routes"] if route["eligible"]]
    ids = [r["id"] for r in eligible]
    choice = None
    if ids:
        recommended = evaluation["recommended_route_id"]
        if st.session_state.get(key) not in ids:
            # Nothing is pre-selected: staff pick the action themselves.
            st.session_state[key] = preferred if preferred in ids else None
        titles = {r["id"]: r["title"] for r in eligible}
        captions = []
        for r in eligible:
            lead = "**Recommended** · " if r["id"] == recommended else ""
            if r["id"] == "hold_for_inspection":
                captions.append(lead + "Keeps the item on hold until staff verify it · no parts reserved")
            elif r.get("net") is None:
                captions.append(f"{lead}{r.get('summary', '')}  \nNo price estimate · {r.get('revenue_label', '')}")
            else:
                captions.append(f"{lead}{r['summary']}  \nExpected return **{money(r['net'])}**")
        with st.container(key="route_choices"):
            choice = st.radio(label, ids, format_func=titles.get, index=None, key=key,
                              captions=captions, width="stretch")
    else:
        st.warning("No action available yet. Review the condition checks, fittings count and stock.")
    blocked = [r for r in evaluation["routes"] if not r["eligible"]]
    if blocked:
        with st.expander("Unavailable actions and reasons"):
            for r in blocked:
                st.caption(f"{r['title']} · {r['reason']}")
    return choice


def review_changes(previous, current):
    """Render nested changes as individual values with their full location."""
    rows = []
    labels = {"missing_qty": "Missing quantity", "damaged_qty": "Damaged quantity",
              "buyer_disclosure": "Buyer wording", "confirmed_by": "Reviewed by"}

    def compare(path, old, new):
        if old == new:
            return
        if old is None and isinstance(new, (dict, list)):
            old = type(new)()
        if new is None and isinstance(old, (dict, list)):
            new = type(old)()
        if isinstance(old, dict) and isinstance(new, dict):
            for key in sorted(old.keys() | new.keys()):
                compare([*path, labels.get(key, key.replace("_", " ").capitalize())], old.get(key), new.get(key))
        elif isinstance(old, list) and isinstance(new, list):
            for index in range(max(len(old), len(new))):
                compare([*path, str(index + 1)], old[index] if index < len(old) else None,
                        new[index] if index < len(new) else None)
        else:
            def value(item):
                if item is None:
                    return "—"
                if isinstance(item, (dict, list)):
                    return json.dumps(item, ensure_ascii=False)
                return str(item)
            rows.append({"Change": " › ".join(path), "Saved": value(old), "Current": value(new)})
    compare([], previous, current)
    return rows


def case_facts(price, credit, manual):
    rows = (("Retail price", price), ("Buyback offer", credit), ("Manual", manual))
    cells = "".join(f"<div><dt>{label}</dt><dd>{escape(str(value))}</dd></div>" for label, value in rows if value is not None)
    st.markdown(f'<dl class="desk-facts">{cells}</dl>', unsafe_allow_html=True)


@st.cache_data(max_entries=80, show_spinner=False)
def reference_thumbnail(raw):
    try:
        with Image.open(BytesIO(raw)) as src:
            image = ImageOps.exif_transpose(src).convert("RGB")
            image.thumbnail((540, 380))
            output = BytesIO()
            image.save(output, "JPEG", quality=83)
            return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None

def _image_url(raw, mime):
    # Streamlit serves each source once per session, including under a base URL path.
    key = "desk-image-" + hashlib.sha256(raw).hexdigest()
    url = runtime.get_instance().media_file_mgr.add(raw, mime, key)
    base = st.get_option("server.baseUrlPath").strip("/")
    return f"/{base}{url}" if base and url.startswith("/") else url


def zoom_image(source, label, *, width="stretch", caption=True, preview=None, container=st):
    """Show a keyboard-accessible thumbnail linked to the original image."""
    if isinstance(source, str) and source.startswith("https://"):
        original = thumbnail = source
    else:
        raw = source.read_bytes() if isinstance(source, Path) else source
        with Image.open(BytesIO(raw)) as image:
            mime = Image.MIME[image.format]
        original = _image_url(raw, mime)
        thumbnail = _image_url(preview, "image/jpeg") if preview is not None else original
    title = escape(label)
    text = f"<figcaption>{title}</figcaption>" if caption else ""
    container.html(
        f'<figure class="desk-photo"><button type="button" data-desk-photo="{escape(original)}" '
        f'data-label="{title}" aria-haspopup="dialog" aria-label="Enlarge image: {title}">'
        f'<img src="{escape(thumbnail)}" alt="{title}" loading="lazy"></button>{text}</figure>',
        width=width,
    )


def _step_actions():
    return st.container(key="step_actions", horizontal=True)


def _money(currency: str, amount) -> str:
    if amount is None:
        return "—"
    return f"{currency} {float(amount):,.2f}"
