"""Employee study workspace. Start the clock before revealing any case evidence."""

import json
import streamlit as st

from recovery.presentation import answer_draft
from recovery.case_evaluation import agent_answer
from recovery.case_evaluation import load_cards, log_photo_access
from recovery.evaluation_ui import show_card
from recovery.gallery import REGRESSION_IDS
from recovery.llm import offline_mode
from recovery.study import ARMS, PILOT_IDS, assist, finish, start


def run_card(card, phase):
    metrics = {"phase": phase}
    answer, model = agent_answer(card, metrics)
    return dict(metrics, answer=answer, model=model, status="submitted")


def render(db):
    st.title("Timed employee study")
    st.caption("Synthetic cases · Use a fictional participant code. Responses stay in the local study database.")
    if receipt := st.session_state.get("employee_receipt"):
        st.success("Answer submitted · timer stopped")
        st.write(f"Receipt · {receipt}")
        if st.button("Return to assignments"):
            del st.session_state.employee_receipt
            st.rerun()
        return
    if "employee_trial" not in st.session_state:
        person, assignment = st.columns(2, gap="medium")
        person = person.container(key="study_person")
        assignment = assignment.container(key="study_assignment")
        person.subheader("Participant")
        assignment.subheader("Assignment")
        participant = person.text_input("Participant code")
        cohort = person.selectbox("Assigned cohort", [0, 1, 2])
        phase = assignment.radio("Phase", ["pilot", "formal", "regression"], horizontal=True)
        case = assignment.selectbox(
            "Assigned case", {"pilot": PILOT_IDS, "formal": tuple(load_cards()), "regression": REGRESSION_IDS}[phase]
        )
        st.info("Start when you are ready to read the case. The timer runs until you submit your final decision.")
        if st.button("Start timed case", type="primary", disabled=not participant.strip()):
            try:
                st.session_state.employee_trial = start(
                    db, participant, cohort, case, phase
                )
            except ValueError as exc:
                st.error(str(exc))
            else:
                st.rerun()
        return
    trial = st.session_state.employee_trial
    receipt = trial["receipt"]
    st.caption(f"Timer running · {trial['phase']} · {trial['arm']} · Case {trial['case_id']}")
    card = load_cards("all")[trial["case_id"]]
    evidence, response = st.columns([1.15, 1], gap="medium")
    evidence = evidence.container(key="research_material")
    response = response.container(key="research_response")
    with evidence:
        st.subheader(card["title"])
        audit = show_card(card)
        if audit:
            log_photo_access(db, receipt, card["id"], "Employee", audit)
    with response:
        st.subheader("Your decision", anchor="response")
        if trial["arm"] == ARMS[1]:
            st.write(
                "Check identity, visible condition, hidden fittings, stability, stock and missing evidence. Record the next action and release conditions."
            )
            with st.expander("Net recovery calculator (use only supplied values)"):
                revenue = st.number_input("Expected revenue", min_value=0.0)
                cost = st.number_input("Total costs including credit", min_value=0.0)
                st.write(f"Estimated net recovery: {revenue-cost:.2f}")
        if trial["arm"] == ARMS[2]:
            if trial["assistance"]:
                result = json.loads(trial["assistance"])
                st.write(
                    result.get("answer")
                    or result.get("error")
                    or "Agent request in progress."
                )
            elif st.button("Request Agent assessment", disabled=offline_mode()):
                try:
                    result = assist(
                        db, receipt, lambda card: run_card(card, trial["phase"])
                    )
                    trial["assistance"] = json.dumps(result)
                    st.rerun()
                except ValueError as exc:
                    st.error(str(exc))
        st.write(card["question"])
        photo = st.radio("Photo access", ["Viewed", "Unavailable"], index=None)
        answer = answer_draft("Final employee decision", trial, receipt)
        if not photo:
            st.caption("Record photo access and enter your decision to submit.")
        st.caption("Submitting locks this answer and stops the timer.")
        if st.button("Submit timed answer", type="primary", disabled=not answer.strip() or not photo):
            try:
                finish(db, receipt, answer, photo, audit)
            except ValueError as exc:
                st.error(str(exc))
            else:
                del st.session_state.employee_trial
                st.session_state.employee_receipt = receipt
                st.rerun()
