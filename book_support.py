"""Reserve compatible service slots from the local CSV inventory.

This is a local booking tool: ``book_slot`` reserves a slot in this run's
in-memory inventory and the script writes the resulting reservations to CSV.
It does not contact a live service-center booking system.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from pathlib import Path
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from config import OPENROUTER_CHAT_COMPLETIONS_URL, OPENROUTER_MODEL_ID

ROOT = Path(__file__).resolve().parent
DEFAULT_MESSAGES = ROOT / "Overnight Fault Message Batch (16 November 2026).csv"
DEFAULT_URGENCY = ROOT / "urgency_results.csv"
DEFAULT_SLOTS = ROOT / "Open Service Slots, Week of 16-21 November 2026.csv"
DEFAULT_OUTPUT = ROOT / "booking_results.csv"
DEFAULT_UNBOOKED = ROOT / "unbooked_messages.csv"
BOOK_SLOT_TOOL = {
    "type": "function",
    "function": {
        "name": "book_slot",
        "description": "Reserve the earliest compatible open service slot for this message.",
        "parameters": {
            "type": "object",
            "properties": {"message_id": {"type": "string"}},
            "required": ["message_id"],
            "additionalProperties": False,
        },
    },
}


class Urgency(StrEnum):
    SAFETY_URGENT = "safety_urgent"
    SOON = "soon"
    ROUTINE = "routine"


ALLOWED_URGENCIES = {Urgency.SAFETY_URGENT, Urgency.SOON, Urgency.ROUTINE}
ALLOWED_FIX_PATHS = {
    "nearest_service_center",
    "mobile_technician",
    "within_10_hours",
    "remote_phone",
}
SLOT_FIELDS = {
    "slot_id",
    "slot_date",
    "slot_start_time",
    "duration_minutes",
    "slot_type",
    "bay_id",
    "technician_id",
    "status",
}


class TriageRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str
    urgency_tag: str
    fix_path: str


class MessageContext(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message_id: str
    service_center: str
    received_at: datetime
    vehicle_alert_code: str = ""
    message_subject: str = ""
    message_text: str = ""
    hand_checked: bool = False
    hand_checked_safety_fault: bool | None = None

    @field_validator("hand_checked_safety_fault", mode="before")
    @classmethod
    def empty_hand_checked_label_is_none(cls, value: object) -> object:
        if value == "":
            return None
        return value


@dataclass(frozen=True)
class ServiceSlot:
    slot_id: str
    starts_at: datetime
    duration_minutes: int
    slot_type: str
    bay_id: str
    technician_id: str
    status: str


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def load_api_key() -> str | None:
    """Read the key from the process environment or the ignored local .env file."""
    env_path = ROOT / ".env"
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            if name.strip() == "OPENROUTER_API_KEY":
                os.environ.setdefault(name.strip(), value.strip().strip("\"'"))
    return os.environ.get("OPENROUTER_API_KEY")


def model_requested_booking(api_key: str, message_id: str, triage: TriageRow) -> bool:
    """Ask the configured model to invoke the booking function for this message."""
    body = json.dumps(
        {
            "model": OPENROUTER_MODEL_ID,
            "temperature": 0,
            "max_tokens": 100,
            "tools": [BOOK_SLOT_TOOL],
            "tool_choice": {"type": "function", "function": {"name": "book_slot"}},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Call the book_slot function exactly once for the provided message_id. "
                        "The local booking function enforces priority, urgency deadlines, "
                        "slot compatibility, and uniqueness. Do not invent a slot or another ID."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "message_id": message_id,
                            "urgency_tag": triage.urgency_tag,
                            "fix_path": triage.fix_path,
                        }
                    ),
                },
            ],
        }
    ).encode("utf-8")
    request = Request(
        OPENROUTER_CHAT_COMPLETIONS_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Title": "Vehicle Support Slot Booking",
        },
        method="POST",
    )
    with urlopen(request, timeout=60) as response:
        envelope = json.loads(response.read().decode("utf-8"))
    tool_calls = envelope["choices"][0]["message"].get("tool_calls", [])
    for tool_call in tool_calls:
        function = tool_call.get("function", {})
        if function.get("name") != "book_slot":
            continue
        arguments = json.loads(function.get("arguments", "{}"))
        return arguments.get("message_id") == message_id
    return False


def parse_slot(row: dict[str, str]) -> ServiceSlot:
    return ServiceSlot(
        slot_id=row["slot_id"],
        starts_at=datetime.combine(
            date.fromisoformat(row["slot_date"]),
            time.fromisoformat(row["slot_start_time"]),
        ),
        duration_minutes=int(row["duration_minutes"]),
        slot_type=row["slot_type"],
        bay_id=row["bay_id"],
        technician_id=row["technician_id"],
        status=row["status"].strip().casefold(),
    )


def slot_types_for(message: MessageContext, triage: TriageRow) -> list[str]:
    """Return slot types matching the action required by this report."""
    if triage.urgency_tag == Urgency.SAFETY_URGENT:
        if triage.fix_path == "mobile_technician":
            return ["mobile_service_visit"]
        return ["service_center_bay"]

    if triage.urgency_tag == Urgency.SOON:
        # Wiper and washer concerns need physical inspection or repair.
        return ["service_center_bay", "mobile_service_visit"]

    issue_text = f"{message.message_subject} {message.message_text}".casefold()
    diagnostic_terms = (
        "app", "software", "screen", "warning", "connectivity", "connection",
        "charging", "charge port", "update", "diagnostic", "remote",
    )
    if any(term in issue_text for term in diagnostic_terms):
        return ["remote_ota_or_diagnostic", "support_callback"]
    return ["support_callback", "remote_ota_or_diagnostic"]


def soon_deadline(message: MessageContext, triage: TriageRow) -> datetime | None:
    if triage.urgency_tag == Urgency.SOON:
        return message.received_at + timedelta(hours=10)
    return None


def use_hand_checked_answer(
    message: MessageContext,
    triage: TriageRow,
) -> tuple[TriageRow, bool]:
    """Apply the audited safety label only when the message was hand checked."""
    if not message.hand_checked:
        return triage, False
    if message.hand_checked_safety_fault is None:
        raise ValueError(f"Missing hand_checked_safety_fault for {message.message_id}")

    if message.hand_checked_safety_fault:
        unsafe_terms = (
            "unsafe", "stopped driving", "disabled", "stranded", "cannot drive",
            "can't drive", "parked at home",
        )
        issue_text = f"{message.message_subject} {message.message_text}".casefold()
        path = "mobile_technician" if any(term in issue_text for term in unsafe_terms) else "nearest_service_center"
        return triage.model_copy(update={"urgency_tag": Urgency.SAFETY_URGENT, "fix_path": path}), True

    issue_text = f"{message.message_subject} {message.message_text}".casefold()
    if (
        any(term in issue_text for term in ("wiper", "windscreen washer", "windshield washer"))
        or message.vehicle_alert_code.startswith("WIP_")
    ):
        return triage.model_copy(update={"urgency_tag": Urgency.SOON, "fix_path": "within_10_hours"}), True
    return triage.model_copy(update={"urgency_tag": Urgency.ROUTINE, "fix_path": "remote_phone"}), True


def book_slot(
    *,
    message_id: str,
    compatible_slot_types: list[str],
    available_slots: list[ServiceSlot],
    reserved_slot_ids: set[str],
    not_before: datetime,
    deadline: datetime | None = None,
) -> ServiceSlot | None:
    """Booking tool: reserve the earliest open, compatible, unique slot."""
    if not message_id:
        return None
    candidates = sorted(available_slots, key=lambda slot: (slot.starts_at, slot.slot_id))
    for slot in candidates:
        if slot.status != "open" or slot.slot_id in reserved_slot_ids:
            continue
        if slot.slot_type not in compatible_slot_types or slot.starts_at < not_before:
            continue
        if deadline is not None and slot.starts_at > deadline:
            continue
        # Slot IDs are the booking identity; a reservation cannot reuse one.
        reserved_slot_ids.add(slot.slot_id)
        return slot
    return None


def priority_key(item: tuple[MessageContext, TriageRow, int]) -> tuple[int, datetime, int]:
    message, triage, original_index = item
    priority = {
        Urgency.SAFETY_URGENT: 0,
        Urgency.SOON: 1,
        Urgency.ROUTINE: 2,
    }[triage.urgency_tag]
    return priority, message.received_at, original_index


def load_inputs(
    messages_path: Path,
    urgency_path: Path,
    slots_path: Path,
) -> tuple[list[tuple[MessageContext, TriageRow, int]], list[ServiceSlot]]:
    raw_messages = read_csv(messages_path)
    raw_urgency = read_csv(urgency_path)
    raw_slots = read_csv(slots_path)

    if not raw_slots:
        raise ValueError("The service slot file has no rows.")
    missing_slot_fields = SLOT_FIELDS - set(raw_slots[0])
    if missing_slot_fields:
        raise ValueError(f"Slot CSV is missing columns: {', '.join(sorted(missing_slot_fields))}")
    if "service_center" not in raw_messages[0]:
        raise ValueError("Message CSV is missing the service_center column.")

    messages_by_id: dict[str, MessageContext] = {}
    for row in raw_messages:
        message = MessageContext.model_validate(row)
        if message.message_id in messages_by_id:
            raise ValueError(f"Duplicate message_id in source messages: {message.message_id}")
        messages_by_id[message.message_id] = message

    joined: list[tuple[MessageContext, TriageRow, int]] = []
    seen_triage_ids: set[str] = set()
    for original_index, row in enumerate(raw_urgency):
        triage = TriageRow.model_validate(row)
        if triage.message_id in seen_triage_ids:
            raise ValueError(f"Duplicate message_id in urgency results: {triage.message_id}")
        if triage.urgency_tag not in ALLOWED_URGENCIES:
            raise ValueError(f"Invalid urgency_tag for {triage.message_id}: {triage.urgency_tag}")
        if triage.fix_path not in ALLOWED_FIX_PATHS:
            raise ValueError(f"Invalid fix_path for {triage.message_id}: {triage.fix_path}")
        message = messages_by_id.get(triage.message_id)
        if message is None:
            raise ValueError(f"No source message for {triage.message_id}")
        seen_triage_ids.add(triage.message_id)
        joined.append((message, triage, original_index))

    if len(joined) != len(raw_messages):
        missing = sorted(set(messages_by_id) - seen_triage_ids)
        raise ValueError(f"Urgency results omit {len(missing)} source messages; first missing: {missing[:5]}")

    slot_ids = [row["slot_id"] for row in raw_slots]
    if len(slot_ids) != len(set(slot_ids)):
        raise ValueError("Slot inventory contains duplicate slot_id values.")

    return joined, [parse_slot(row) for row in raw_slots]


def write_csv(path: Path, rows: list[dict[str, str]], fieldnames: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--messages", type=Path, default=DEFAULT_MESSAGES)
    parser.add_argument("--urgency", type=Path, default=DEFAULT_URGENCY)
    parser.add_argument("--slots", type=Path, default=DEFAULT_SLOTS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--unbooked", type=Path, default=DEFAULT_UNBOOKED)
    parser.add_argument(
        "--as-of-date",
        type=date.fromisoformat,
        help="Ignore slots before this date. Defaults to the current date and time; set an earlier date to replay a historical schedule.",
    )
    parser.add_argument(
        "--deterministic-only",
        action="store_true",
        help="Reserve slots through the local booking function without calling OpenRouter.",
    )
    parser.add_argument(
        "--strict-soon-deadline",
        action="store_true",
        help="Leave soon messages unbooked if no compatible slot is available within 10 hours.",
    )
    args = parser.parse_args()

    try:
        joined, slots = load_inputs(args.messages, args.urgency, args.slots)
    except (OSError, ValueError, ValidationError) as exc:
        parser.error(str(exc))

    now = datetime.now().replace(second=0, microsecond=0)
    planning_date = args.as_of_date or now.date()
    planning_start = datetime.combine(planning_date, time.min) if args.as_of_date else now
    queued = sorted(joined, key=priority_key)
    reservations: list[dict[str, str]] = []
    reserved_ids: set[str] = set()
    late_queue: list[tuple[int, str, list[str], datetime, datetime]] = []
    routine_fallback_queue: list[tuple[int, str, datetime]] = []
    api_key = None if args.deterministic_only else load_api_key()
    model_tool_calls = 0
    model_tool_errors = 0
    hand_checked_count = 0
    hand_checked_agreements = 0
    hand_checked_overrides = 0

    for index, (message, original_triage, _) in enumerate(queued, start=1):
        triage, hand_checked_applied = use_hand_checked_answer(message, original_triage)
        if message.hand_checked:
            hand_checked_count += 1
            expected_safety = bool(message.hand_checked_safety_fault)
            if (original_triage.urgency_tag == Urgency.SAFETY_URGENT) == expected_safety:
                hand_checked_agreements += 1
            if triage.urgency_tag != original_triage.urgency_tag:
                hand_checked_overrides += 1
        compatible = slot_types_for(message, triage)
        deadline = soon_deadline(message, triage)
        # A report's slot cannot precede the planning time or the report itself.
        not_before = max(planning_start, message.received_at)
        has_candidate = any(
            candidate.status == "open"
            and candidate.slot_id not in reserved_ids
            and candidate.slot_type in compatible
            and candidate.starts_at >= not_before
            and (deadline is None or candidate.starts_at <= deadline)
            for candidate in slots
        )
        model_requested = False
        if api_key and has_candidate:
            try:
                model_requested = model_requested_booking(api_key, message.message_id, triage)
                if model_requested:
                    model_tool_calls += 1
            except Exception:
                # Do not retry a failed model request; the local booking function
                # still enforces all scheduling constraints.
                model_tool_errors += 1
        slot = book_slot(
            message_id=message.message_id,
            compatible_slot_types=compatible,
            available_slots=slots,
            reserved_slot_ids=reserved_ids,
            not_before=not_before,
            deadline=deadline,
        )
        if slot is None:
            future_compatible = [
                candidate for candidate in slots
                if candidate.status == "open" and candidate.slot_type in compatible
                and candidate.slot_id not in reserved_ids
            ]
            if future_compatible and all(candidate.starts_at < planning_start for candidate in future_compatible):
                reason = "No compatible slots on or after the planning date; listed slots have expired."
            elif deadline is not None and not any(
                candidate.status == "open" and candidate.slot_type in compatible
                and candidate.slot_id not in reserved_ids
                and not_before <= candidate.starts_at
                and (not args.strict_soon_deadline or candidate.starts_at <= deadline)
                for candidate in slots
            ):
                reason = (
                    "No compatible open slot within 10 hours of the message."
                    if args.strict_soon_deadline
                    else "No remaining compatible open slot, including after the 10-hour window."
                )
            else:
                reason = "No remaining open slot of a compatible type."
            reservations.append(
                {
                    "message_id": message.message_id,
                    "service_center": message.service_center,
                    "urgency_tag": triage.urgency_tag,
                    "fix_path": triage.fix_path,
                    "hand_checked": str(message.hand_checked).lower(),
                    "hand_checked_safety_fault": (
                        str(message.hand_checked_safety_fault).lower() if message.hand_checked else ""
                    ),
                    "urgency_source": "hand_checked_safety_fault" if hand_checked_applied else "urgency_results",
                    "booking_status": "unbooked",
                    "late": "false",
                    "slot_fallback": "false",
                    "slot_id": "",
                    "slot_date": "",
                    "slot_start_time": "",
                    "slot_type": "",
                    "bay_id": "",
                    "technician_id": "",
                    "reason": (
                        "No compatible open slot within 10 hours; queued for a late slot."
                        if deadline is not None and not args.strict_soon_deadline
                        else reason
                    ),
                }
            )
            if deadline is not None and not args.strict_soon_deadline:
                late_queue.append((len(reservations) - 1, message.message_id, compatible, not_before, deadline))
            elif triage.urgency_tag == Urgency.ROUTINE:
                routine_fallback_queue.append((len(reservations) - 1, message.message_id, not_before))
        else:
            reservations.append(
                {
                    "message_id": message.message_id,
                    "service_center": message.service_center,
                    "urgency_tag": triage.urgency_tag,
                    "fix_path": triage.fix_path,
                    "hand_checked": str(message.hand_checked).lower(),
                    "hand_checked_safety_fault": (
                        str(message.hand_checked_safety_fault).lower() if message.hand_checked else ""
                    ),
                    "urgency_source": "hand_checked_safety_fault" if hand_checked_applied else "urgency_results",
                    "booking_status": "booked",
                    "late": "false",
                    "slot_fallback": "false",
                    "slot_id": slot.slot_id,
                    "slot_date": slot.starts_at.date().isoformat(),
                    "slot_start_time": slot.starts_at.time().isoformat(timespec="minutes"),
                    "slot_type": slot.slot_type,
                    "bay_id": slot.bay_id,
                    "technician_id": slot.technician_id,
                    "reason": (
                        "Reserved after the model called the book_slot function."
                        if model_requested
                        else "Reserved by local fallback after no valid model tool call."
                    ),
                }
            )
        if index % 25 == 0 or index == len(queued):
            print(f"Processed {index}/{len(queued)}", flush=True)

    late_booked = 0
    for reservation_index, message_id, compatible, not_before, deadline in late_queue:
        slot = book_slot(
            message_id=message_id,
            compatible_slot_types=compatible,
            available_slots=slots,
            reserved_slot_ids=reserved_ids,
            not_before=not_before,
        )
        if slot is None:
            reservations[reservation_index]["reason"] = "No remaining compatible open slot, including after the 10-hour window."
            continue
        record = reservations[reservation_index]
        record.update(
            {
                "booking_status": "booked_late",
                "late": "true",
                "slot_id": slot.slot_id,
                "slot_date": slot.starts_at.date().isoformat(),
                "slot_start_time": slot.starts_at.time().isoformat(timespec="minutes"),
                "slot_type": slot.slot_type,
                "bay_id": slot.bay_id,
                "technician_id": slot.technician_id,
                "reason": "Booked after the 10-hour window; flagged late.",
            }
        )
        late_booked += 1

    routine_fallback_booked = 0
    all_slot_types = sorted({slot.slot_type for slot in slots})
    for reservation_index, message_id, not_before in routine_fallback_queue:
        slot = book_slot(
            message_id=message_id,
            compatible_slot_types=all_slot_types,
            available_slots=slots,
            reserved_slot_ids=reserved_ids,
            not_before=not_before,
        )
        if slot is None:
            reservations[reservation_index]["reason"] = "No leftover open slot of any type after the message time."
            continue
        record = reservations[reservation_index]
        record.update(
            {
                "booking_status": "booked_fallback",
                "slot_fallback": "true",
                "slot_id": slot.slot_id,
                "slot_date": slot.starts_at.date().isoformat(),
                "slot_start_time": slot.starts_at.time().isoformat(timespec="minutes"),
                "slot_type": slot.slot_type,
                "bay_id": slot.bay_id,
                "technician_id": slot.technician_id,
                "reason": "Routine message assigned to a leftover open slot type by request.",
            }
        )
        routine_fallback_booked += 1

    fields = [
        "message_id", "service_center", "urgency_tag", "fix_path", "hand_checked",
        "hand_checked_safety_fault", "urgency_source", "booking_status", "late", "slot_fallback",
        "slot_id", "slot_date", "slot_start_time", "slot_type", "bay_id", "technician_id", "reason",
    ]
    write_csv(args.output, reservations, fields)
    unbooked = [row for row in reservations if row["booking_status"] == "unbooked"]
    write_csv(args.unbooked, unbooked, fields)
    unbooked_by_urgency = Counter(row["urgency_tag"] for row in unbooked)
    unbooked_by_reason = Counter(row["reason"] for row in unbooked)

    summary = {
        "planning_date": planning_date.isoformat(),
        "total_messages": len(reservations),
        "booked": len(reservations) - len(unbooked),
        "unbooked": len(unbooked),
        "booked_late": late_booked,
        "routine_fallback_booked": routine_fallback_booked,
        "unique_slots_reserved": len(reserved_ids),
        "model_tool_calls": model_tool_calls,
        "model_tool_errors": model_tool_errors,
        "booking_mode": "deterministic_only" if args.deterministic_only else "model_tool_with_local_fallback",
        "hand_checked_messages": hand_checked_count,
        "hand_checked_safety_agreement_before_override": hand_checked_agreements,
        "hand_checked_urgency_overrides": hand_checked_overrides,
        "unbooked_by_urgency": dict(unbooked_by_urgency),
        "unbooked_by_reason": dict(unbooked_by_reason),
        "slot_inventory_has_service_center": "service_center" in read_csv(args.slots)[0],
        "note": "Local CSV reservations only; no live booking system is connected.",
    }
    summary_path = args.output.with_name("booking_summary.json")
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(
        f"Booked {summary['booked']}/{summary['total_messages']} locally; "
        f"unbooked {summary['unbooked']}. Details: {args.output}; unbooked: {args.unbooked}"
    )
    if summary["slot_inventory_has_service_center"] is False:
        print("Note: slot inventory has no service_center field; centers come from the message records.")
    print("Note: these are local CSV reservations, not bookings submitted to a live service system.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
