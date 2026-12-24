# Vehicle Urgency Rules

A small Python package that models vehicle issue reports and assigns one of three urgency tags: `safety_urgent`, `soon`, or `routine`.

## Rules

1. Any reported issue involving brakes, pedals, steering, or steering pulls is `safety_urgent`, regardless of the supplied code or system category. Pedals sinking or going further down, soft or spongy pedals, and grinding when stopping also count even if the word “brake” is absent.
2. The safety codes `BRK_a001`, `BRK_w003`, `ABS_w002`, `ESP_w003`, and `EPAS_w202.NONE` are `safety_urgent`.
3. Wiper issues are `soon` and should be checked within 10 hours.
4. Other issues are `routine` and can be checked remotely over the phone.

## Prompt note

Key prompt: "Anything related to brake, pedals or steering means its safety_urgent tag no matter the code category it falls into."

One change made when translating that prompt into code: I made brake, pedal, and steering terms in the reported symptom take priority over the code and category, so an unlisted code still receives `safety_urgent` when the description mentions one of those concerns.

The classifier asks for exactly two fields, `urgency_tag` and `fix_path`, with the allowed values listed above. Its safety prompt explicitly covers pedals sinking or going further down, soft or spongy pedals, and grind/grinding while slowing or stopping even when “brake” is absent. The returned values are validated with the Pydantic `UrgencyAssessment` model.

Urgent reports should be checked at the nearest service centre when safe to travel. If travelling may be unsafe, arrange for a qualified technician to come to the vehicle. The models record this as the recommended action; they do not diagnose a vehicle or dispatch help.

## Usage

```python
from vehicle_urgency_rules import IssueReport, assess_urgency

report = IssueReport(
    code="GEN_123",
    category="electrical",
    description="Steering pulls to the left",
)
assessment = assess_urgency(report)
print(assessment.urgency_tag)  # safety_urgent
print(assessment.recommended_action)
```

## Overnight message batch

`classify_batch.py` sends one OpenRouter request per CSV message, using the free model router (`openrouter/free`) configured in `config.py`. It reads `OPENROUTER_API_KEY` from the environment or the local `.env` file. Keep `.env` private; it is ignored by Git.

The batch output contains only `message_id`, `urgency_tag`, and `fix_path`. The four allowed fix paths are:

- `nearest_service_center`: safety urgent when the message does not indicate that travel is unsafe.
- `mobile_technician`: safety urgent when the vehicle is stopped, disabled, or travel is risky.
- `within_10_hours`: wiper or washer issues tagged `soon`.
- `remote_phone`: routine issues.

Install the package, set `OPENROUTER_API_KEY` in `.env`, and run:

```powershell
python -m pip install -e .
python classify_batch.py
```

The default input is `Overnight Fault Message Batch (16 November 2026).csv`; optional first and second arguments override the input and output paths. A third optional argument marks leading rows whose calls were already attempted during an interrupted run; those rows receive the local fallback and are not called again. The script sends only the alert code, message subject, and message text. It does not retry failed calls; it applies the local safety-first fallback for that row and records the failed call's message ID and error type in a separate errors CSV.

The committed `urgency_results.csv` contains one row for each of the 300 messages. In this run, only one OpenRouter response was usable; the other rows use the local fallback. The raw customer messages and detailed error CSV remain local and ignored by Git.

## Slot booking

`book_support.py` joins the urgency results to the source messages and prioritizes `safety_urgent`, then `soon`, then `routine`. For each message with a compatible future slot, the configured OpenRouter model is asked to call the `book_slot` function. That function reserves the earliest open compatible slot and prevents reuse of a `slot_id`; if the model call fails or omits a valid tool call, the local scheduler calls the same function directly. Soon messages are first offered slots within 10 hours; if none are available, the earliest later compatible slot is booked and marked `late=true` (use `--strict-soon-deadline` to disable late bookings). Once urgent and soon messages are assigned, routine messages may use any leftover open slot type; those assignments are marked `slot_fallback=true`. The script writes a full `booking_results.csv`, an `unbooked_messages.csv`, and `booking_summary.json`.

The booking script joins source messages and urgency rows by `message_id`. When `hand_checked` is true, `hand_checked_safety_fault` overrides whether the urgency is safety urgent; unchecked rows retain the urgency result because their false value is not a verified label.

Run it with:

```powershell
python book_support.py
```

By default, slots before the current date and time are excluded. Use `--as-of-date YYYY-MM-DD` to replay a historical schedule and `--deterministic-only` to skip model calls. The supplied slot inventory has no `service_center` column, so the script carries the message's requested center into the result and treats the slot inventory as shared across centers. The function reserves slots in a local CSV plan; no live service-center booking system is connected.

## Morning fault queue

The Streamlit page in `app.py` reads the message, urgency, and booking CSV outputs. It sorts safety-urgent messages first, then soon, then routine; within each level, earlier `received_at` values appear first. It shows the message, urgency, fix path, booking details, and service center.

### Queue page prompt

Key prompt used to build the page: “Build a Streamlit page called Morning fault queue in `app.py`. Read `classify_batch.py` and `book_support.py`. Order messages with `safety_urgent` first, then the other urgency levels, and show earlier arrivals first within each level. Show each message's urgency tag, fix path, booked slot, and service center. Add a paste box that classifies a new message, validates it with the Pydantic model, books a slot, adds it to the queue, and updates the counts.”

One change made after the initial page prompt: added an **Urgent wait** column that calculates arrival-to-slot wait time for booked safety-urgent messages and marks waits over 24 hours with a warning symbol.

The page also has a **Tag and book** form. It sends a pasted message through `classify_batch.py`, validates the result with `UrgencyAssessment`, and uses `book_support.py`'s `book_slot` function to reserve an unused compatible slot. You can supply a message ID or let the page generate one. Optional received date and time fields default independently to the latest arrival timestamp in the overnight batch. New entries are stored in local `manual_*.csv` files, which are ignored by Git, and appear in the queue after the page refreshes. If no future compatible slot is open, the message is still added with an unbooked status.

Install and launch it with:

```powershell
python -m pip install -e ".[dashboard]"
streamlit run app.py
```
