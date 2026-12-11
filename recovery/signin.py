"""Local employee sign-in for the staff workbench."""
import base64
import hmac
import os
from uuid import uuid4
from pathlib import Path

import streamlit as st
from streamlit import runtime
from streamlit.errors import StreamlitSecretNotFoundError


ASSETS = Path(__file__).parent


@st.cache_data(show_spinner=False)
def _data_url(path: Path, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _scene():
    poster = _data_url(ASSETS / "staff-scan.webp", "image/webp")
    first_frame = _data_url(ASSETS / "staff-pickup.webp", "image/webp")
    # Stream the film independently of the login form, including on prefixed preview URLs.
    clip = runtime.get_instance().media_file_mgr.add(str(ASSETS / "staff-scan.mp4"), "video/mp4", "signin-film").lstrip("/")
    image = ASSETS.parent / "data/catalogue/202.758.14.jpg"
    thumbnail = f'<img src="{_data_url(image, "image/jpeg")}" alt="">' if image.is_file() else ""
    st.html(f"""
      <section class="signin-art" aria-label="A customer wheels in a KALLAX shelf. An employee scans the label, compares the catalogue card with the shelf and returns the scanner to its stand.">
        <div class="signin-brand"><span class="brand-mark" aria-hidden="true">◈</span>Buyback &amp; resale</div>
        <div class="scan-stage" aria-hidden="true">
          <img class="scan-poster" alt="" src="{poster}">
          <video class="scan-film" muted playsinline loop preload="none" poster="{first_frame}" data-clip="{clip}"></video>
          <div class="scan-preview">
            <div class="preview-title"><span class="preview-mark">◈</span>Match product</div>
            <div class="preview-item">
              {thumbnail}
              <div><strong>KALLAX</strong><small><span>White shelf unit</span> <span>77 × 77 cm</span></small><small>202.758.14</small></div>
            </div>
            <span class="preview-action">Confirm match</span>
          </div>
        </div>
        <div class="scan-caption">Furniture drop-off</div>
        <button type="button" class="scan-control" aria-label="Play scanning animation" hidden>
          <span class="pause-symbol" aria-hidden="true">Ⅱ</span>
          <span class="play-symbol" aria-hidden="true">▶</span>
        </button>
      </section>
      <script>{(ASSETS / "signin-motion.js").read_text()}</script>
    """, unsafe_allow_javascript=True)


def _accounts():
    try:
        return st.secrets.get("staff_accounts", {})
    except StreamlitSecretNotFoundError:
        return {}


def _submit(id_key, password_key, demo):
    account = st.session_state[id_key].strip()
    password = st.session_state[password_key]
    st.session_state[password_key] = ""
    if not account or not password:
        st.session_state.staff_login_error = "Enter your staff ID and password."
        return
    if not demo:
        expected = _accounts().get(account)
        if not isinstance(expected, str) or not hmac.compare_digest(password.encode(), expected.encode()):
            st.session_state.staff_login_error = "The staff ID or password is incorrect. Try again."
            return
    st.session_state.staff_account = account
    st.session_state.pop("staff_login_error", None)


def team_assignments():
    try:
        if "staff_teams" in st.secrets:
            return {employee: tuple(teams) for employee, teams in st.secrets["staff_teams"].items()}
    except StreamlitSecretNotFoundError:
        pass
    return None


def _demo_login_enabled():
    if team_assignments() is not None:
        return False
    override = os.getenv("RECOVERY_DEMO_LOGIN")
    if override is not None:
        return override == "1"
    return st.get_option("server.address") in ("127.0.0.1", "::1", "localhost")


def sign_in():
    demo = _demo_login_enabled()
    suffix = st.session_state.get("signin_generation", "")
    id_key = "staff_login_id" + suffix
    password_key = "staff_login_password" + suffix
    with st.container(key="signin"):
        art, form_column = st.columns([1.06, 1], gap=None)
        with art:
            _scene()
        with form_column, st.container(key="signin_panel"):
            st.title("Staff sign in", anchor=False)
            st.write("For this preview, enter any staff ID and a made-up password."
                     if demo else "Access your furniture assessment workbench.")
            with st.form("staff_signin", border=False):
                st.text_input("Staff ID", key=id_key, autocomplete="username")
                st.text_input("Password", type="password", key=password_key,
                              autocomplete="current-password")
                if error := st.session_state.get("staff_login_error"):
                    st.error(error)
                configured = demo or bool(_accounts())
                if not configured:
                    st.info("Staff accounts haven’t been set up yet. Contact the workbench administrator.")
                st.form_submit_button("Sign in", type="primary", width="stretch",
                                      on_click=_submit, args=(id_key, password_key, demo), disabled=not configured)


def _sign_out():
    st.session_state.clear()
    st.session_state.signin_generation = uuid4().hex


def sign_out_button():
    st.button("Sign out", icon=":material/logout:", on_click=_sign_out)
