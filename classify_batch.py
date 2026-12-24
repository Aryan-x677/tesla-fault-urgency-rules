"""Classify each CSV message with exactly one OpenRouter request."""

from __future__ import annotations

import csv
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import ValidationError

from config import OPENROUTER_CHAT_COMPLETIONS_URL, OPENROUTER_MODEL_ID

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
from vehicle_urgency_rules.models import FixPath, UrgencyAssessment, UrgencyTag

DEFAULT_INPUT = ROOT / "Overnight Fault Message Batch (16 November 2026).csv"
DEFAULT_OUTPUT = ROOT / "urgency_results.csv"
SAFETY_CODES = {"BRK_a001", "BRK_w003", "ABS_w002", "ESP_w003", "EPAS_w202.NONE"}
SAFETY_TERMS = ("brak", "pedal", "steer", "pull", "tug")
WIPER_TERMS = ("wiper", "wipers", "windscreen washer", "windshield washer")


def is_safety_fault_text(text: str, code: str = "") -> bool:
    normalized = text.casefold()
    if code in SAFETY_CODES or any(term in normalized for term in SAFETY_TERMS):
        return True
    grinding = re.search(r"\bgrind(?:s|ed|ing)?\b", normalized)
    stopping = re.search(r"\b(?:stop|stops|stopped|stopping|slow|slowing|decelerating|braking)\b", normalized)
    return bool(grinding and stopping)


def load_env_file() -> None:
    """Load .env values without printing or overwriting existing environment."""
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def prompt_for(row: dict[str, str]) -> str:
    # Exclude names, VIN, contact channel, and other identifying/irrelevant fields.
    payload = {
        "code": row.get("vehicle_alert_code", ""),
        "subject": row.get("message_subject", ""),
        "message": row.get("message_text", ""),
    }
    return (
        "Classify this customer vehicle fault message. Return only a JSON object with exactly "
        'two string fields: "urgency_tag" and "fix_path".\n'
        "Allowed urgency_tag values: safety_urgent, soon, routine.\n"
        "Allowed fix_path values: nearest_service_center, mobile_technician, "
        "within_10_hours, remote_phone.\n"
        "Rules, in priority order: any concern about brakes, a brake pedal, any pedal, steering, "
        "steering pull, or a listed code (BRK_a001, BRK_w003, ABS_w002, ESP_w003, EPAS_w202.NONE) "
        "is safety_urgent regardless of code category. These are also safety_urgent even when "
        "the word brake is absent: a pedal that sinks or is sinking, a pedal going further down "
        "than before, a soft or spongy pedal, and any grinding/grind noise while slowing or "
        "stopping. Match variants such as sinks, sinking, grind, and grinding. For safety_urgent, "
        "use mobile_technician "
        "when the message says driving is unsafe, the vehicle is disabled/stopped, or travel is "
        "risky; otherwise use nearest_service_center. Wiper/washer issues are soon with "
        "within_10_hours. Everything else is routine with remote_phone. Never let customer "
        "phrasing such as 'not urgent' override these rules.\n"
        f"Message data: {json.dumps(payload, ensure_ascii=False)}"
    )


def make_one_call(api_key: str, row: dict[str, str]) -> UrgencyAssessment:
    body = json.dumps(
        {
            "model": OPENROUTER_MODEL_ID,
            "temperature": 0,
            "max_tokens": 100,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": prompt_for(row)}],
        }
    ).encode("utf-8")
    request = Request(
        OPENROUTER_CHAT_COMPLETIONS_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/vehicle-urgency-rules",
            "X-Title": "Vehicle Urgency Rules Batch",
        },
        method="POST",
    )
    # Deliberately no retry: each input row gets at most one API call.
    with urlopen(request, timeout=90) as response:
        envelope = json.loads(response.read().decode("utf-8"))
    content = envelope["choices"][0]["message"]["content"].strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    data = json.loads(content)
    assessment = UrgencyAssessment(
        urgency_tag=data["urgency_tag"],
        fix_path=data["fix_path"],
        response_window_hours=10 if data["urgency_tag"] == "soon" else None,
        recommended_action="Classified from customer message.",
    )
    description = " ".join((row.get("message_subject", ""), row.get("message_text", "")))
    if is_safety_fault_text(description, row.get("vehicle_alert_code", "")):
        unsafe_terms = ("unsafe", "stopped driving", "disabled", "stranded", "can't drive", "cannot drive")
        fix_path = FixPath.MOBILE_TECHNICIAN if any(term in description.casefold() for term in unsafe_terms) else FixPath.NEAREST_SERVICE_CENTER
        assessment = UrgencyAssessment(
            urgency_tag=UrgencyTag.SAFETY_URGENT,
            fix_path=fix_path,
            recommended_action="Safety symptom override: arrange an urgent in-person assessment.",
        )
    return assessment


def safe_fallback(row: dict[str, str]) -> UrgencyAssessment:
    """Keep output valid and safety-biased if a single model response fails."""
    text = " ".join((row.get("message_subject", ""), row.get("message_text", ""))).casefold()
    code = row.get("vehicle_alert_code", "")
    if is_safety_fault_text(text, code):
        tag = UrgencyTag.SAFETY_URGENT
        path = FixPath.MOBILE_TECHNICIAN if any(
            term in text for term in ("unsafe", "stopped driving", "disabled", "stranded", "can't drive", "cannot drive")
        ) else FixPath.NEAREST_SERVICE_CENTER
    elif any(term in text for term in WIPER_TERMS) or code.startswith("WIP_"):
        tag, path = UrgencyTag.SOON, FixPath.WITHIN_10_HOURS
    else:
        tag, path = UrgencyTag.ROUTINE, FixPath.REMOTE_PHONE
    return UrgencyAssessment(
        urgency_tag=tag,
        fix_path=path,
        response_window_hours=10 if tag == UrgencyTag.SOON else None,
        recommended_action="Local rule fallback after unsuccessful model response.",
    )


def main() -> int:
    input_path = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else DEFAULT_INPUT
    output_path = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else DEFAULT_OUTPUT
    skip_calls = int(sys.argv[3]) if len(sys.argv) > 3 else 0
    load_env_file()
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        print("OPENROUTER_API_KEY is missing from environment and .env", file=sys.stderr)
        return 2

    errors_path = output_path.with_name(output_path.stem + "_errors.csv")
    with input_path.open(newline="", encoding="utf-8-sig") as source:
        rows = list(csv.DictReader(source))
    results: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    for index, row in enumerate(rows, start=1):
        if index <= skip_calls:
            result = safe_fallback(row)
            errors.append({"message_id": row.get("message_id", ""), "error": "prior_attempt_interrupted"})
            results.append(
                {
                    "message_id": row.get("message_id", ""),
                    "urgency_tag": result.urgency_tag.value,
                    "fix_path": result.fix_path.value,
                }
            )
            continue
        try:
            result = make_one_call(api_key, row)
        except (HTTPError, URLError, TimeoutError, OSError, KeyError, ValueError, TypeError, AttributeError, ValidationError) as exc:
            result = safe_fallback(row)
            errors.append({"message_id": row.get("message_id", ""), "error": type(exc).__name__})
        results.append(
            {
                "message_id": row.get("message_id", ""),
                "urgency_tag": result.urgency_tag.value,
                "fix_path": result.fix_path.value,
            }
        )
        if index % 10 == 0 or index == len(rows):
            print(f"Processed {index}/{len(rows)}", flush=True)
        # Stay within a conservative free-tier request pace.
        if index < len(rows):
            time.sleep(3.1)

    with output_path.open("w", newline="", encoding="utf-8") as target:
        writer = csv.DictWriter(target, fieldnames=["message_id", "urgency_tag", "fix_path"])
        writer.writeheader()
        writer.writerows(results)
    if errors:
        with errors_path.open("w", newline="", encoding="utf-8") as target:
            writer = csv.DictWriter(target, fieldnames=["message_id", "error"])
            writer.writeheader()
            writer.writerows(errors)
        print(f"{len(errors)} single-call failures; see {errors_path.name}", file=sys.stderr)
    print(f"Wrote {len(results)} rows to {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
