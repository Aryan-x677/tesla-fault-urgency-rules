from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class UrgencyTag(StrEnum):
    """The only urgency labels accepted by this package."""

    SAFETY_URGENT = "safety_urgent"
    SOON = "soon"
    ROUTINE = "routine"


SAFETY_CODES = frozenset(
    {"BRK_a001", "BRK_w003", "ABS_w002", "ESP_w003", "EPAS_w202.NONE"}
)


class IssueReport(BaseModel):
    """A customer-reported issue; urgency labels are not supplied by callers."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    code: str = Field(min_length=1, description="Diagnostic or service code")
    category: str = Field(min_length=1, description="System/category assigned to the code")
    description: str = Field(min_length=1, description="Customer's description of the symptom")


class UrgencyAssessment(BaseModel):
    """Validated triage outcome and next-step guidance."""

    model_config = ConfigDict(extra="forbid")

    tag: UrgencyTag
    response_window_hours: int | None = Field(default=None, ge=0)
    recommended_action: str


_SAFETY_TERMS = ("brake", "brakes", "pedal", "steering", "steer", "pulls")
_WIPER_TERMS = ("wiper", "wipers", "windscreen washer", "windshield washer")


def _contains_term(text: str, terms: tuple[str, ...]) -> bool:
    normalized = text.casefold()
    return any(term in normalized for term in terms)


def assess_urgency(report: IssueReport) -> UrgencyAssessment:
    """Apply symptom overrides first, then known codes, then category defaults."""

    symptom = report.description
    category = report.category
    code = report.code

    # Brake, pedal, and steering concerns always override code/category mapping.
    if _contains_term(symptom, _SAFETY_TERMS):
        return UrgencyAssessment(
            tag=UrgencyTag.SAFETY_URGENT,
            recommended_action=(
                "Arrange an urgent check at the nearest service centre if safe to travel; "
                "otherwise arrange for a qualified technician to come to the vehicle."
            ),
        )

    if code in SAFETY_CODES:
        return UrgencyAssessment(
            tag=UrgencyTag.SAFETY_URGENT,
            recommended_action=(
                "Arrange an urgent check at the nearest service centre if safe to travel; "
                "otherwise arrange for a qualified technician to come to the vehicle."
            ),
        )

    if _contains_term(symptom, _WIPER_TERMS) or _contains_term(category, _WIPER_TERMS):
        return UrgencyAssessment(
            tag=UrgencyTag.SOON,
            response_window_hours=10,
            recommended_action="Have the issue checked within 10 hours.",
        )

    return UrgencyAssessment(
        tag=UrgencyTag.ROUTINE,
        recommended_action="Check the issue remotely over the phone.",
    )
