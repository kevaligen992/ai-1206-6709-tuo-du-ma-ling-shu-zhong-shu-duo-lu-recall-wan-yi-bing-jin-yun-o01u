"""Data contracts for integer bag quota and Decimal tonnage allocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any


class AllocationStatus(str, Enum):
    """Explicit outcome states of cooperative quota splitting."""

    FULFILLED = "FULFILLED"
    PARTIAL_STOCK_CONSTRAINED = "PARTIAL_STOCK_CONSTRAINED"
    EMPTY_ELIGIBLE_POOL = "EMPTY_ELIGIBLE_POOL"
    OOD_ABORTED = "OOD_ABORTED"


@dataclass(frozen=True)
class BaseQuotaAllocation:
    """Per-base integer bag and Decimal tonnage assignment."""

    base_id: str
    base_name: str
    zone_code: str
    variety: str
    generation: str
    calibrated_prob: Decimal
    exact_quota: Decimal
    allocated_bags: int
    allocated_tonnes: Decimal
    available_bags: int
    remainder_awarded: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_id": self.base_id,
            "base_name": self.base_name,
            "zone_code": self.zone_code,
            "variety": self.variety,
            "generation": self.generation,
            "calibrated_prob": str(self.calibrated_prob),
            "exact_quota": str(self.exact_quota.quantize(Decimal("0.0001"))),
            "allocated_bags": self.allocated_bags,
            "allocated_tonnes": str(self.allocated_tonnes),
            "available_bags": self.available_bags,
            "remainder_awarded": self.remainder_awarded,
        }


@dataclass(frozen=True)
class QuotaAllocationPlan:
    """Complete cooperative dispatch quota plan with conservation verification."""

    request_id: str
    status: AllocationStatus
    target_bags: int
    target_tonnes: Decimal
    total_allocated_bags: int
    total_allocated_tonnes: Decimal
    unfulfilled_bags: int
    conservation_verified: bool
    allocations: tuple[BaseQuotaAllocation, ...]
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status.value,
            "target_bags": self.target_bags,
            "target_tonnes": str(self.target_tonnes),
            "total_allocated_bags": self.total_allocated_bags,
            "total_allocated_tonnes": str(self.total_allocated_tonnes),
            "unfulfilled_bags": self.unfulfilled_bags,
            "conservation_verified": self.conservation_verified,
            "allocations": [a.to_dict() for a in self.allocations],
            "diagnostics": self.diagnostics,
        }
