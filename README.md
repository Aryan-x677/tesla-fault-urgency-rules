# Vehicle Urgency Rules

A small Python package that models vehicle issue reports and assigns one of three urgency tags: `safety_urgent`, `soon`, or `routine`.

## Rules

1. Any reported issue involving brakes, a brake pedal, steering, or steering pulls is `safety_urgent`, regardless of the supplied code or system category.
2. The safety codes `BRK_a001`, `BRK_w003`, `ABS_w002`, `ESP_w003`, and `EPAS_w202.NONE` are `safety_urgent`.
3. Wiper issues are `soon` and should be checked within 10 hours.
4. Other issues are `routine` and can be checked remotely over the phone.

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
print(assessment.tag)  # safety_urgent
print(assessment.recommended_action)
```
