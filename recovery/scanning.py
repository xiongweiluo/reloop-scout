"""Read furniture labels against the local catalogue without fetching scanned URLs."""
from pathlib import Path
import re
from urllib.parse import urlsplit

import streamlit as st
from streamlit.components.v1 import declare_component


_scanner = declare_component("furniture_label", path=str(Path(__file__).with_name("label_scanner")))
_NUMERIC = re.compile(r"([0-9]{3})[. ]?([0-9]{3})[. ]?([0-9]{2})")


def article_from_label(text: str) -> str | None:
    if not isinstance(text, str) or len(text) > 2048:
        return None
    text = text.strip()
    match = _NUMERIC.fullmatch(text)
    if match:
        return ".".join(match.groups())
    try:
        url = urlsplit(text)
        if url.scheme != "https" or url.hostname not in {"ikea.com", "www.ikea.com"}:
            return None
    except ValueError:
        return None
    match = re.fullmatch(r"/(?:[a-z]{2}/[a-z]{2}/)?p/(?:[\w-]+-)?s?([0-9]{8})/?", url.path)
    return article_from_label(match[1]) if match else None


def scan_label(key: str) -> tuple[bool, str | None]:
    """Consume each scan once so ordinary reruns preserve subsequent manual edits."""
    event = _scanner(key=key, default=None, tab_index=0)
    if not isinstance(event, dict) or not isinstance(event.get("id"), str):
        return False, None
    seen = key + "_seen"
    if st.session_state.get(seen) == event["id"]:
        return False, None
    st.session_state[seen] = event["id"]
    return True, article_from_label(event.get("text"))
