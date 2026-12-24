"""Streamlit dashboard for the morning vehicle fault queue."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import streamlit as st


ROOT = Path(__file__).resolve().parent
MESSAGE_FILE = ROOT / "Overnight Fault Message Batch (16 November 2026).csv"
URGENCY_FILE = ROOT / "urgency_results.csv"
BOOKING_FILE = ROOT / "booking_results.csv"
URGENCY_ORDER = {"safety_urgent": 0, "soon": 1, "routine": 2}
URGENCY_OPTIONS = ["safety_urgent", "soon", "routine"]


@st.cache_data(show_spinner="Loading the latest queue...")
def load_queue() -> pd.DataFrame:
    messages = pd.read_csv(MESSAGE_FILE, dtype=str, keep_default_na=False)
    urgency = pd.read_csv(URGENCY_FILE, dtype=str, keep_default_na=False)
    bookings = pd.read_csv(BOOKING_FILE, dtype=str, keep_default_na=False)

    for name, frame in (("message", messages), ("urgency", urgency), ("booking", bookings)):
        if "message_id" not in frame.columns:
            raise ValueError(f"The {name} CSV is missing message_id.")
        if frame["message_id"].duplicated().any():
            raise ValueError(f"The {name} CSV contains duplicate message_id values.")

    required_messages = {"message_id", "received_at", "service_center", "message_subject", "message_text"}
    required_urgency = {"message_id", "urgency_tag", "fix_path"}
    required_bookings = {"message_id", "booking_status", "slot_id", "slot_date", "slot_start_time", "slot_type"}
    for label, frame, required in (
        ("message", messages, required_messages),
        ("urgency", urgency, required_urgency),
        ("booking", bookings, required_bookings),
    ):
        missing = required - set(frame.columns)
        if missing:
            raise ValueError(f"The {label} CSV is missing columns: {', '.join(sorted(missing))}.")

    queue = messages.merge(urgency, on="message_id", how="left", validate="one_to_one")
    booking_columns = [
        "message_id", "urgency_tag", "fix_path", "booking_status", "slot_id",
        "slot_date", "slot_start_time", "slot_type", "late", "slot_fallback", "service_center",
    ]
    booking_columns = [column for column in booking_columns if column in bookings.columns]
    booking_view = bookings[booking_columns].rename(
        columns={
            "urgency_tag": "booked_urgency_tag",
            "fix_path": "booked_fix_path",
            "service_center": "booked_service_center",
        }
    )
    queue = queue.merge(booking_view, on="message_id", how="left", validate="one_to_one")

    # Booking output includes hand-checked corrections, so it is authoritative when present.
    if "booked_urgency_tag" in queue:
        queue["urgency_tag"] = queue["booked_urgency_tag"].replace("", pd.NA).fillna(queue["urgency_tag"])
    if "booked_fix_path" in queue:
        queue["fix_path"] = queue["booked_fix_path"].replace("", pd.NA).fillna(queue["fix_path"])
    if "booked_service_center" in queue:
        queue["service_center"] = queue["booked_service_center"].replace("", pd.NA).fillna(queue["service_center"])

    for column in ("booking_status", "slot_id", "slot_date", "slot_start_time", "slot_type", "late", "slot_fallback"):
        if column not in queue:
            queue[column] = ""
        queue[column] = queue[column].fillna("")
    queue["urgency_tag"] = queue["urgency_tag"].fillna("unclassified")
    queue["fix_path"] = queue["fix_path"].fillna("unassigned")
    queue["service_center"] = queue["service_center"].fillna("Not provided")
    queue["booking_status"] = queue["booking_status"].replace("", "unbooked")

    queue["_urgency_order"] = queue["urgency_tag"].map(URGENCY_ORDER).fillna(len(URGENCY_ORDER))
    queue["_received_at_sort"] = pd.to_datetime(queue["received_at"], errors="coerce")
    return queue.sort_values(
        ["_urgency_order", "_received_at_sort", "message_id"],
        ascending=[True, True, True],
        na_position="last",
        kind="stable",
    ).reset_index(drop=True)


def booked_slot_label(row: pd.Series) -> str:
    if not row["slot_id"]:
        return "Not booked"
    prefix = []
    if str(row.get("late", "")).casefold() == "true":
        prefix.append("LATE")
    if str(row.get("slot_fallback", "")).casefold() == "true":
        prefix.append("FALLBACK TYPE")
    details = " | ".join(
        part for part in (
            row["slot_id"],
            f"{row['slot_date']} {row['slot_start_time']}".strip(),
            row["slot_type"],
        ) if part
    )
    return f"{' | '.join(prefix)} | {details}" if prefix else details


st.set_page_config(page_title="Morning fault queue", layout="wide")
st.title("Morning fault queue")
st.caption("Safety first, then earliest arrival within each urgency level.")

try:
    queue = load_queue()
except FileNotFoundError as exc:
    st.error(f"Required queue file not found: {Path(exc.filename or '').name}")
    st.stop()
except (pd.errors.ParserError, ValueError) as exc:
    st.error(f"Could not load the fault queue: {exc}")
    st.stop()

queue["booked_slot"] = queue.apply(booked_slot_label, axis=1)
booked_mask = queue["slot_id"].ne("")
late_mask = queue["late"].str.casefold().eq("true")
fallback_mask = queue["slot_fallback"].str.casefold().eq("true")

metric_cols = st.columns(5)
metric_cols[0].metric("Messages", len(queue))
metric_cols[1].metric("Safety urgent", int(queue["urgency_tag"].eq("safety_urgent").sum()))
metric_cols[2].metric("Soon", int(queue["urgency_tag"].eq("soon").sum()))
metric_cols[3].metric("Booked", int(booked_mask.sum()))
metric_cols[4].metric("Needs a slot", int((~booked_mask).sum()))

with st.sidebar:
    st.header("Queue filters")
    selected_urgencies = st.multiselect(
        "Urgency",
        options=URGENCY_OPTIONS,
        default=URGENCY_OPTIONS,
    )
    booking_filter = st.selectbox(
        "Booking status",
        options=["All", "Booked", "Booked late", "Fallback type", "Unbooked"],
    )
    search = st.text_input("Search messages", placeholder="ID, center, subject, or text")

visible = queue[queue["urgency_tag"].isin(selected_urgencies)].copy()
if booking_filter == "Booked":
    visible = visible[booked_mask.loc[visible.index] & ~late_mask.loc[visible.index]]
elif booking_filter == "Booked late":
    visible = visible[late_mask.loc[visible.index]]
elif booking_filter == "Fallback type":
    visible = visible[fallback_mask.loc[visible.index]]
elif booking_filter == "Unbooked":
    visible = visible[~booked_mask.loc[visible.index]]

if search.strip():
    term = search.strip().casefold()
    searchable = visible[["message_id", "service_center", "message_subject", "message_text"]].fillna("")
    mask = searchable.apply(lambda column: column.str.casefold().str.contains(term, regex=False)).any(axis=1)
    visible = visible[mask]

st.subheader(f"Messages ({len(visible)})")
st.dataframe(
    visible[
        [
            "message_id", "received_at", "urgency_tag", "fix_path", "booking_status",
            "booked_slot", "service_center", "message_subject", "message_text",
        ]
    ],
    hide_index=True,
    use_container_width=True,
    height=600,
    column_config={
        "message_id": st.column_config.TextColumn("Message ID", width="small"),
        "received_at": st.column_config.TextColumn("Arrived", width="medium"),
        "urgency_tag": st.column_config.TextColumn("Urgency", width="small"),
        "fix_path": st.column_config.TextColumn("Action", width="medium"),
        "booking_status": st.column_config.TextColumn("Booking", width="small"),
        "booked_slot": st.column_config.TextColumn("Booked slot", width="large"),
        "service_center": st.column_config.TextColumn("Service center", width="medium"),
        "message_subject": st.column_config.TextColumn("Subject", width="medium"),
        "message_text": st.column_config.TextColumn("Customer message", width="large"),
    },
)

if visible.empty:
    st.info("No messages match these filters.")
else:
    selected_id = st.selectbox("Inspect a message", visible["message_id"].tolist())
    selected = visible.loc[visible["message_id"] == selected_id].iloc[0]
    with st.container(border=True):
        detail_cols = st.columns(4)
        detail_cols[0].markdown(f"**Urgency**  \n`{selected['urgency_tag']}`")
        detail_cols[1].markdown(f"**Action**  \n`{selected['fix_path']}`")
        detail_cols[2].markdown(f"**Service center**  \n{selected['service_center']}")
        detail_cols[3].markdown(f"**Booked slot**  \n{selected['booked_slot']}")
        st.markdown(f"**{selected['message_subject']}**")
        st.write(selected["message_text"])
        st.caption(f"{selected['message_id']} | Arrived {selected['received_at']}")

if late_mask.any() or fallback_mask.any():
    st.caption(
        f"Booking notes: {int(late_mask.sum())} late; {int(fallback_mask.sum())} use a fallback slot type."
    )
