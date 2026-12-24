"""Streamlit dashboard for the morning vehicle fault queue."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

import pandas as pd
import streamlit as st

from book_support import (
    MessageContext,
    TriageRow,
    book_slot,
    load_api_key,
    parse_slot,
    read_csv as read_booking_csv,
    slot_types_for,
    soon_deadline,
)
from classify_batch import make_one_call, safe_fallback
from vehicle_urgency_rules.models import UrgencyAssessment


ROOT = Path(__file__).resolve().parent
MESSAGE_FILE = ROOT / "Overnight Fault Message Batch (16 November 2026).csv"
URGENCY_FILE = ROOT / "urgency_results.csv"
BOOKING_FILE = ROOT / "booking_results.csv"
SLOTS_FILE = ROOT / "Open Service Slots, Week of 16-21 November 2026.csv"
MANUAL_MESSAGES_FILE = ROOT / "manual_queue_messages.csv"
MANUAL_URGENCY_FILE = ROOT / "manual_urgency_results.csv"
MANUAL_BOOKINGS_FILE = ROOT / "manual_booking_results.csv"
URGENCY_ORDER = {"safety_urgent": 0, "soon": 1, "routine": 2}
URGENCY_OPTIONS = ["safety_urgent", "soon", "routine"]


@st.cache_data(show_spinner="Loading the latest queue...")
def load_queue() -> pd.DataFrame:
    messages = pd.read_csv(MESSAGE_FILE, dtype=str, keep_default_na=False)
    urgency = pd.read_csv(URGENCY_FILE, dtype=str, keep_default_na=False)
    bookings = pd.read_csv(BOOKING_FILE, dtype=str, keep_default_na=False)
    manual_messages = read_optional_csv(MANUAL_MESSAGES_FILE)
    manual_urgency = read_optional_csv(MANUAL_URGENCY_FILE)
    manual_bookings = read_optional_csv(MANUAL_BOOKINGS_FILE)
    if not manual_messages.empty:
        messages = pd.concat([messages, manual_messages], ignore_index=True, sort=False)
    if not manual_urgency.empty:
        urgency = pd.concat([urgency, manual_urgency], ignore_index=True, sort=False)
    if not manual_bookings.empty:
        bookings = pd.concat([bookings, manual_bookings], ignore_index=True, sort=False)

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


def read_optional_csv(path: Path) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def append_private_row(path: Path, row: dict[str, str], columns: list[str]) -> None:
    if path.exists() and path.stat().st_size:
        existing = pd.read_csv(path, dtype=str, keep_default_na=False)
    else:
        existing = pd.DataFrame(columns=columns)
    if "message_id" in existing.columns and row["message_id"] in set(existing["message_id"]):
        raise ValueError(f"Message {row['message_id']} is already in the manual queue.")
    combined = pd.concat([existing, pd.DataFrame([row], columns=columns)], ignore_index=True)
    combined.to_csv(path, index=False, encoding="utf-8")


def latest_batch_arrival() -> datetime:
    arrivals = pd.to_datetime(
        pd.read_csv(MESSAGE_FILE, usecols=["received_at"], dtype=str)["received_at"],
        errors="coerce",
    ).dropna()
    if arrivals.empty:
        raise ValueError("The overnight batch has no valid received_at timestamps.")
    return arrivals.max().to_pydatetime()


def make_new_booking(
    message: MessageContext,
    triage: TriageRow,
    urgency_source: str,
) -> dict[str, str]:
    slots = [parse_slot(row) for row in read_booking_csv(SLOTS_FILE)]
    reserved_ids: set[str] = set()
    for path in (BOOKING_FILE, MANUAL_BOOKINGS_FILE):
        existing = read_optional_csv(path)
        if "slot_id" in existing.columns and "booking_status" in existing.columns:
            reserved_ids.update(
                existing.loc[
                    existing["booking_status"].str.startswith("booked") & existing["slot_id"].ne(""),
                    "slot_id",
                ].tolist()
            )

    compatible = slot_types_for(message, triage)
    not_before = message.received_at
    deadline = soon_deadline(message, triage)
    slot = book_slot(
        message_id=message.message_id,
        compatible_slot_types=compatible,
        available_slots=slots,
        reserved_slot_ids=reserved_ids,
        not_before=not_before,
        deadline=deadline,
    )
    late = False
    slot_fallback = False

    # Preserve the batch policy: soon can use a later slot, marked late.
    if slot is None and deadline is not None:
        slot = book_slot(
            message_id=message.message_id,
            compatible_slot_types=compatible,
            available_slots=slots,
            reserved_slot_ids=reserved_ids,
            not_before=not_before,
        )
        late = slot is not None and slot.starts_at > deadline

    # Routine messages may use any leftover open slot type after preferred remote slots.
    if slot is None and triage.urgency_tag == "routine":
        slot = book_slot(
            message_id=message.message_id,
            compatible_slot_types=sorted({candidate.slot_type for candidate in slots}),
            available_slots=slots,
            reserved_slot_ids=reserved_ids,
            not_before=not_before,
        )
        slot_fallback = slot is not None

    record = {
        "message_id": message.message_id,
        "service_center": message.service_center,
        "urgency_tag": triage.urgency_tag,
        "fix_path": triage.fix_path,
        "hand_checked": "false",
        "hand_checked_safety_fault": "",
        "urgency_source": urgency_source,
        "booking_status": "unbooked",
        "late": str(late).lower(),
        "slot_fallback": str(slot_fallback).lower(),
        "slot_id": "",
        "slot_date": "",
        "slot_start_time": "",
        "slot_type": "",
        "bay_id": "",
        "technician_id": "",
        "reason": "No compatible future slot is currently open.",
    }
    if slot is not None:
        record.update(
            {
                "booking_status": "booked_late" if late else ("booked_fallback" if slot_fallback else "booked"),
                "slot_id": slot.slot_id,
                "slot_date": slot.starts_at.date().isoformat(),
                "slot_start_time": slot.starts_at.time().isoformat(timespec="minutes"),
                "slot_type": slot.slot_type,
                "bay_id": slot.bay_id,
                "technician_id": slot.technician_id,
                "reason": (
                    "Booked after the 10-hour window; flagged late."
                    if late
                    else "Booked in a leftover slot type." if slot_fallback else "Booked in a compatible slot."
                ),
            }
        )
    return record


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

notice = st.session_state.pop("intake_notice", None)
if notice:
    if notice["booking_status"] == "unbooked":
        st.warning(
            f"{notice['message_id']} was tagged {notice['urgency_tag']} but has no future compatible slot. "
            "It was added to the queue as unbooked."
        )
    else:
        st.success(
            f"{notice['message_id']} was tagged {notice['urgency_tag']} and added to the queue "
            f"({notice['booking_status']})."
        )
    if notice["urgency_source"] == "local_fallback":
        st.info("The model response was unusable, so classify_batch.py's safety-first fallback supplied the tag.")

st.subheader("Add a message")
known_centers = sorted(center for center in queue["service_center"].unique() if center and center != "Not provided")
if not known_centers:
    known_centers = ["Not provided"]
try:
    batch_latest_arrival = latest_batch_arrival()
except (OSError, ValueError, pd.errors.ParserError) as exc:
    st.error(f"Could not determine the batch's latest arrival time: {exc}")
    st.stop()

with st.form("manual_fault_intake", clear_on_submit=True):
    intake_cols = st.columns([2, 1])
    with intake_cols[0]:
        pasted_message = st.text_area(
            "Paste the customer message",
            height=140,
            placeholder="Paste the reported fault and any relevant symptoms...",
        )
    with intake_cols[1]:
        intake_center = st.selectbox("Service center", known_centers)
        intake_code = st.text_input("Alert code (optional)", value="NONE")
        intake_id = st.text_input("Message ID (optional)", placeholder="Generated if left blank")
        intake_date = st.text_input("Received date (optional, YYYY-MM-DD)", placeholder="Uses latest batch date")
        intake_time = st.text_input("Received time (optional, HH:MM)", placeholder="Uses latest batch time")
        st.caption(f"Blank date/time defaults to {batch_latest_arrival:%Y-%m-%d %H:%M}.")
    submitted = st.form_submit_button("Tag and book", type="primary")

if submitted:
    if not pasted_message.strip():
        st.error("Paste a message before tagging it.")
    else:
        now = datetime.now().replace(microsecond=0)
        message_id = intake_id.strip() or f"MAN-{now:%Y%m%d%H%M%S}-{uuid4().hex[:6].upper()}"
        if message_id in set(queue["message_id"]):
            st.error(f"Message ID {message_id} is already in the queue.")
            st.stop()
        try:
            selected_date = date.fromisoformat(intake_date.strip()) if intake_date.strip() else batch_latest_arrival.date()
            selected_time = time.fromisoformat(intake_time.strip()) if intake_time.strip() else batch_latest_arrival.time()
            received_at = datetime.combine(selected_date, selected_time)
        except ValueError:
            st.error("Received date must use YYYY-MM-DD and received time must use HH:MM.")
            st.stop()
        message_row = {
            "message_id": message_id,
            "received_at": received_at.isoformat(timespec="seconds"),
            "channel": "morning_queue",
            "customer_name": "",
            "vehicle_model": "",
            "model_year": "",
            "vin_last6": "",
            "odometer_km": "",
            "service_center": intake_center,
            "vehicle_alert_code": intake_code.strip() or "NONE",
            "message_subject": "Pasted support message",
            "message_text": pasted_message.strip(),
            "hand_checked": "FALSE",
            "hand_checked_safety_fault": "",
        }
        classify_input = {
            "message_id": message_id,
            "vehicle_alert_code": message_row["vehicle_alert_code"],
            "message_subject": message_row["message_subject"],
            "message_text": message_row["message_text"],
        }
        try:
            api_key = load_api_key()
            if not api_key:
                raise RuntimeError("OPENROUTER_API_KEY is missing from the environment and .env.")
            try:
                assessment = make_one_call(api_key, classify_input)
                urgency_source = "model"
            except Exception:
                assessment = safe_fallback(classify_input)
                urgency_source = "local_fallback"

            # Revalidate the classifier output against the project's Pydantic model.
            assessment = UrgencyAssessment.model_validate(assessment.model_dump())
            triage = TriageRow(
                message_id=message_id,
                urgency_tag=assessment.urgency_tag.value,
                fix_path=assessment.fix_path.value,
            )
            context = MessageContext.model_validate(message_row)
            booking = make_new_booking(context, triage, urgency_source)

            append_private_row(
                MANUAL_MESSAGES_FILE,
                message_row,
                [
                    "message_id", "received_at", "channel", "customer_name", "vehicle_model",
                    "model_year", "vin_last6", "odometer_km", "service_center", "vehicle_alert_code",
                    "message_subject", "message_text", "hand_checked", "hand_checked_safety_fault",
                ],
            )
            append_private_row(
                MANUAL_URGENCY_FILE,
                {
                    "message_id": message_id,
                    "urgency_tag": assessment.urgency_tag.value,
                    "fix_path": assessment.fix_path.value,
                },
                ["message_id", "urgency_tag", "fix_path"],
            )
            append_private_row(
                MANUAL_BOOKINGS_FILE,
                booking,
                [
                    "message_id", "service_center", "urgency_tag", "fix_path", "hand_checked",
                    "hand_checked_safety_fault", "urgency_source", "booking_status", "late",
                    "slot_fallback", "slot_id", "slot_date", "slot_start_time", "slot_type",
                    "bay_id", "technician_id", "reason",
                ],
            )
            load_queue.clear()
            st.session_state["intake_notice"] = {
                "message_id": message_id,
                "urgency_tag": triage.urgency_tag,
                "booking_status": booking["booking_status"],
                "urgency_source": urgency_source,
            }
            st.rerun()
        except Exception as exc:
            st.error(f"Could not tag and book the message: {exc}")

queue["booked_slot"] = queue.apply(booked_slot_label, axis=1)
booked_mask = queue["slot_id"].ne("")
queue["wait_until_slot"] = "—"
arrival_times = pd.to_datetime(queue["received_at"], errors="coerce")
slot_times = pd.to_datetime(
    queue["slot_date"].astype(str) + " " + queue["slot_start_time"].astype(str),
    errors="coerce",
)
wait_hours = (slot_times - arrival_times).dt.total_seconds() / 3600
safety_rows = queue["urgency_tag"].eq("safety_urgent") & booked_mask
queue.loc[safety_rows & wait_hours.notna(), "wait_until_slot"] = wait_hours.loc[safety_rows & wait_hours.notna()].map(lambda hours: f"{hours:.1f} hours")
over_day_mask = safety_rows & wait_hours.gt(24)
queue.loc[over_day_mask, "wait_until_slot"] = "⚠ " + queue.loc[over_day_mask, "wait_until_slot"]
if over_day_mask.any():
    overdue_ids = ", ".join(queue.loc[over_day_mask, "message_id"].astype(str).tolist())
    st.warning(f"{int(over_day_mask.sum())} safety-urgent message(s) wait more than 24 hours for a booked slot: {overdue_ids}")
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
    search = st.text_input(
        "Search messages",
        value=st.query_params.get("message", ""),
        placeholder="ID, center, subject, or text",
    )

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
def highlight_long_urgent_waits(frame: pd.DataFrame) -> pd.DataFrame:
    styles = pd.DataFrame("", index=frame.index, columns=frame.columns)
    long_wait = frame["wait_until_slot"].astype(str).str.startswith("⚠")
    styles.loc[long_wait, :] = "background-color: #fff1f0; color: #8a1c13; font-weight: 600"
    return styles


st.dataframe(
    visible[
        [
            "message_id", "received_at", "urgency_tag", "fix_path", "booking_status",
            "booked_slot", "wait_until_slot", "service_center", "message_subject", "message_text",
        ]
    ].style.apply(highlight_long_urgent_waits, axis=None),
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
        "wait_until_slot": st.column_config.TextColumn("Urgent wait", width="small"),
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
