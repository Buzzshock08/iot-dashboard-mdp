"""dashboard.py - Streamlit UI for the exam monitoring project.

Run with:  streamlit run dashboard.py
Needs database.py and students_sample.csv in the same folder.
"""

from datetime import datetime

import pandas as pd
import streamlit as st

import database as db

REFRESH_SECONDS = 2
CSV_PATH = "students_sample.csv"

st.set_page_config(page_title="Exam Monitor", layout="wide")


# ---------- helpers ----------
def fmt_time(ts):
    """Unix timestamp -> 'HH:MM:SS'."""
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def color_status(value):
    if value == "OK":
        return "background-color: #1b5e20; color: white"
    if value == "SUS":
        return "background-color: #b71c1c; color: white"
    return ""


@st.cache_resource
def setup():
    """Create tables once. Load the CSV only if there are no students yet."""
    db.init_db()
    if not db.list_students():
        db.import_students_csv(CSV_PATH)
    return True


setup()

# ---------- sidebar: controls ----------
st.sidebar.title("Controls")

# Venue this setup is running in (tags from other venues become invalid)
all_students = db.list_students()
venues = sorted({s["venue_id"] for s in all_students})
current_venue = db.get_setting("current_venue")
if venues:
    venue = st.sidebar.selectbox(
        "Current venue",
        venues,
        index=venues.index(current_venue) if current_venue in venues else 0,
    )
    if venue != current_venue:
        db.set_setting("current_venue", venue)
        st.rerun()

# Overall ON/OFF switch (starts from whatever the database says)
monitoring_on = st.sidebar.toggle(
    "Monitoring ON", value=db.get_setting("monitoring_on") == "1"
)
db.set_monitoring(monitoring_on)

# Which student the ESP32 watches. Only students in this venue who have a tag.
watchable = [s for s in db.list_students(current_venue) if s["uid"]]
if not watchable:
    st.sidebar.warning("No students with tags in this venue.")
else:
    labels = {s["uid"]: f'{s["name"]} ({s["roll_no"]})' for s in watchable}
    uids = list(labels)
    saved = db.get_setting("monitored_uid")
    chosen = st.sidebar.selectbox(
        "Student to monitor",
        uids,
        index=uids.index(saved) if saved in uids else 0,
        format_func=lambda u: labels[u],
    )
    if st.sidebar.button("Switch to this student"):
        db.set_monitored_tag(chosen)
        st.rerun()

st.title("Exam Monitoring Dashboard")
tab_status, tab_verify, tab_alerts = st.tabs(
    ["Status", "Verification", "Camera alerts"]
)


# ---------- tab 1: status (refreshes by itself) ----------
@st.fragment(run_every=REFRESH_SECONDS)
def status_tab():
    rows = db.get_status_rows()
    if not rows:
        st.info("No students in this venue.")
        return

    df = pd.DataFrame(rows)
    df["monitored"] = df["monitored"].map({True: "Yes", False: "No"})
    df = df.rename(columns={
        "roll_no": "Roll no", "name": "Name", "uid": "Tag",
        "monitored": "Monitored", "status": "Status", "reason": "Details",
    })

    if (df["Status"] == "SUS").any():
        st.error("Warning: a monitored student is flagged SUS")
    elif (df["Monitored"] == "Yes").any():
        st.success("Monitored student is OK")
    else:
        st.info("Nobody is being monitored right now (monitoring is OFF or no student selected).")

    st.dataframe(
        df.style.map(color_status, subset=["Status"]),
        hide_index=True,
    )


with tab_status:
    status_tab()


# ---------- tab 2: verification ----------
with tab_verify:
    st.subheader("Verify a tag")
    uid = st.text_input("Tag UID", placeholder="e.g. A1B2C3D4")
    if uid.strip():
        result = db.verify_tag(uid)
        if result["valid"]:
            st.success(f'VALID: {result["reason"]}')
        else:
            st.error(f'INVALID: {result["reason"]}')
        if result["student"]:
            s = result["student"]
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Roll no", s["roll_no"])
            c2.metric("Name", s["name"])
            c3.metric("Department", s["department"])
            c4.metric("Venue", s["venue_id"])

    @st.fragment(run_every=REFRESH_SECONDS)
    def recent_scans():
        st.subheader("Recent scans")
        scans = db.recent_scans_verified()
        if not scans:
            st.caption("No scans yet.")
            return
        table = pd.DataFrame([{
            "Last seen": fmt_time(r["last_seen"]),
            "Tag": r["uid"],
            "Result": "VALID" if r["valid"] else "INVALID",
            "Name": r["student"]["name"] if r["student"] else "-",
            "Reason": r["reason"],
        } for r in scans])
        st.dataframe(table, use_container_width=True, hide_index=True)

    recent_scans()

    st.subheader("All students")
    st.dataframe(
        pd.DataFrame(all_students).rename(columns={
            "roll_no": "Roll no", "name": "Name", "department": "Department",
            "venue_id": "Venue", "uid": "Tag"}),
        hide_index=True,
    )


# ---------- tab 3: camera alerts (refreshes by itself) ----------
@st.fragment(run_every=REFRESH_SECONDS)
def alerts_tab():
    alerts = db.recent_alerts()
    if not alerts:
        st.caption("No alerts yet.")
        return
    st.dataframe(
        pd.DataFrame([{
            "Time": fmt_time(a["created_at"]),
            "Source": a["source"],
            "Tag": a["uid"] or "-",
            "Message": a["message"],
        } for a in alerts]),
        hide_index=True,
    )


with tab_alerts:
    alerts_tab()
