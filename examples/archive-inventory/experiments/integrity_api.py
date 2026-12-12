"""Sketch assessment output usable directly after a hashing pass."""

from dataclasses import dataclass
from typing import Literal

from archive_inventory.model import Inventory
from archive_inventory.scan import STRUCTURAL_DIAGNOSTICS

AssessmentStatus = Literal["clean", "suspect", "damaged", "indeterminate"]


@dataclass(frozen=True)
class IntegrityAssessment:
    status: AssessmentStatus
    evidence: tuple[str, ...]
    unknown: bool


def assess(data: Inventory) -> IntegrityAssessment:
    # A library implementation can classify the typed events as it records them.
    codes = {issue["code"] for issue in data["issues"]}
    codes.update(
        issue["code"] for member in data["members"] for issue in member["issues"]
    )
    damage = {"CorruptionError", "TruncatedError", "SizeMismatch"} & codes
    suspicion = STRUCTURAL_DIAGNOSTICS & data["diagnostics"].keys()
    unknown = data["status"] != "complete" and (
        bool(codes - damage) or not (damage or suspicion)
    )
    status: AssessmentStatus
    if damage:
        status = "damaged"
    elif suspicion:
        status = "suspect"
    elif unknown:
        status = "indeterminate"
    else:
        status = "clean"
    return IntegrityAssessment(status, tuple(sorted(codes | suspicion)), unknown)
