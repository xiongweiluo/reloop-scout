"""Start workflow tests after the separately tested staff sign-in."""
from pathlib import Path
from time import monotonic, sleep

from streamlit.testing.v1 import AppTest

from recovery.tickets import TicketStore


def staff_app(path, **kwargs):
    app = AppTest.from_file(path, **kwargs)
    app.session_state["staff_account"] = "test-staff"
    return app


def open_item(app, case_id):
    app.button(key="global_history").click().run()
    if any(b.key == "resume_" + case_id for b in app.button):
        app.button(key="resume_" + case_id).click().run()
        return
    # Sample fixtures have no registrar and are outside the personal item list.
    app.session_state["pending_case"] = case_id
    app.session_state["pending_case_step"] = 0
    app.run()


def finish_photo_review(app):
    """AppTest has no browser timer to poll a background review."""
    case_id = app.session_state.loaded_case
    job = app.session_state["photo_jobs"].get(case_id)
    if not job:
        return
    root = Path(app._script_path).parent
    store = TicketStore(root / "var" / "recovery.db", root)
    deadline = monotonic() + 300
    while monotonic() < deadline:
        saved = store.photo_job(case_id, "review", job["fingerprint"])
        if saved is not None and saved["status"] != "running":
            app.run()
            return
        sleep(0.05)
    raise TimeoutError("Photo review did not finish")


def open_team_order(app, ticket_id):
    """Receiving teams record progress from Team work orders, not from the desk."""
    app.button(key="global_orders").click().run()
    app.button(key="pick_" + ticket_id).click().run()


def send_button(app):
    """The hand-off button names the receiving team, so find it by its prefix."""
    return next(b for b in app.button if b.label.startswith("Send to ") or b.label == "Update and send")
