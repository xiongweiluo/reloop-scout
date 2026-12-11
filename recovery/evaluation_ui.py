"""Local participant workspace for the original and multi-photo evaluation decks."""

from pathlib import Path
import time
from uuid import uuid4

import streamlit as st

from recovery.presentation import answer_draft, zoom_image

from recovery.case_evaluation import CARD_DIR, log_photo_access, agent_answer, load_cards, submit
from recovery.gallery import complete, load_photos
from recovery.llm import AgentUnavailable, codex_mode, api_key, offline_mode


def render(db: Path):
    st.title("Case practice")
    st.caption("Synthetic cases · Illustrations show product types. Verify reported faults separately.")
    controls, selection = st.columns(2, gap="large")
    deck = controls.segmented_control("Photo deck", ["Sample cases (30)", "Gallery (5)"], default="Sample cases (30)", key="practice_deck", required=True)
    cards = load_cards("gallery" if deck == "Gallery (5)" else "original")
    case_id = selection.selectbox("Case card", list(cards), format_func=lambda i: f"{i} · {cards[i]['title']}")
    card = cards[case_id]
    evidence, response = st.columns([1.15, 1], gap="medium")
    evidence = evidence.container(key="research_material")
    response = response.container(key="research_response")
    with response:
        st.subheader("Assessment", anchor="response")
        actor = st.radio("Respondent", ["Employee", "Agent"], horizontal=True)
        slot = f"case_eval_{actor}_{case_id}"
        if slot not in st.session_state:
            st.session_state[slot] = {"id": str(uuid4()), "submitted": False, "started": time.time()}
        attempt = st.session_state[slot]
    with evidence:
        st.subheader(card["title"])
        audit = show_card(card)
    with response:
        if audit:
            log_photo_access(db, attempt["id"], case_id, actor, audit)
        if audit and not complete(card, audit):
            st.error("Incomplete photo set. Restore the listed images before submitting.")
            return
        if attempt["submitted"]:
            st.success(f"Answer submitted. Receipt: {attempt['id']}")
            st.text(attempt["answer"])
            return
        metrics = {"phase": "regression" if deck == "Gallery (5)" else "practice", "arm": actor, "started": attempt["started"], "cost_usd": 0.0, **audit}
        if actor == "Employee":
            st.write(card["question"])
            st.caption("Draft · submit when your decision is complete.")
            answer = answer_draft("Your decision and reasoning", attempt, attempt["id"])
            if not st.button("Submit employee answer", type="primary", disabled=not answer.strip()):
                return
            model = ""
        else:
            if offline_mode():
                st.info("Offline mode disables model requests.")
                return
            if not codex_mode() and not api_key():
                st.info("Configure OPENAI_API_KEY to run the Agent on this case.")
                return
            if not st.button("Generate and submit Agent answer", type="primary"):
                return
            try:
                with st.spinner("Reading the case and photograph…"):
                    answer, model = agent_answer(card, metrics)
            except AgentUnavailable as exc:
                st.error(str(exc))
                return
        try:
            metrics["elapsed_seconds"] = time.time() - attempt["started"]
            submit(db, attempt["id"], case_id, actor, answer, model, metrics)
        except ValueError as exc:
            st.error(str(exc))
            return
        st.session_state[slot] = {**attempt, "submitted": True, "answer": answer}
        st.rerun()


def show_card(card):
    st.write(card["intake"])
    st.write(card["question"])
    st.markdown("[Go to response](#response)")
    audit = {}
    if "photos" in card:
        images = iter(load_photos(card, CARD_DIR, audit))
        for index, entry in enumerate(audit["photos"]):
            if index % 2 == 0:
                slots = st.columns(2)
            with slots[index % 2]:
                if entry["status"] == "decoded":
                    zoom_image(next(images), entry["label"])
                else:
                    st.error(entry["label"] + " unavailable")
    else:
        photo = CARD_DIR / card["photo"]
        if photo.is_file():
            zoom_image(photo, card["photo_caption"])
        else:
            st.warning("Sample illustration unavailable. Record the missing view in your response.")
    st.caption(f"{card['credit']} · {card['terms']}")
    st.markdown("[Return to response](#response)")
    return audit
