"""Data contracts for IPS-debiased ranking and free-energy OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any

from seed_potato_recall.base_multi_hit.contracts import BaseCandidateHit


class CalibrationStatus(str, Enum):
    """Explicit outcome state of IPS + energy calibration."""

    CALIBRATED = "CALIBRATED"
    OOD_REJECTED = "OOD_REJECTED"
    EMPTY_ELIGIBLE_POOL = "EMPTY_ELIGIBLE_POOL"


@dataclass(frozen=True)
class CalibratedBaseCandidate:
    """Single eligible seed-potato base enriched with IPS weight and calibrated probability."""

    hit: BaseCandidateHit
    raw_propensity: float
    clipped_propensity: float
    ips_weight: float
    raw_logit: float
    calibrated_prob: float
    decimal_prob: Decimal
    calibrated_rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_id": self.hit.base.base_id,
            "base_name": self.hit.base.base_name,
            "zone_code": self.hit.base.zone_code,
            "variety": self.hit.base.variety,
            "generation": self.hit.base.generation,
            "available_bags": self.hit.base.available_bags,
            "fused_score": round(self.hit.fused_score, 6),
            "raw_propensity": round(self.raw_propensity, 6),
            "clipped_propensity": round(self.clipped_propensity, 6),
            "ips_weight": round(self.ips_weight, 6),
            "raw_logit": round(self.raw_logit, 6),
            "calibrated_prob": round(self.calibrated_prob, 9),
            "decimal_prob": str(self.decimal_prob),
            "calibrated_rank": self.calibrated_rank,
        }


@dataclass(frozen=True)
class EceBenchmarkReport:
    """Expected Calibration Error comparison before and after temperature scaling."""

    uncalibrated_ece: float
    calibrated_ece: float
    optimal_temperature: float
    sample_count: int
    num_bins: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "uncalibrated_ece": round(self.uncalibrated_ece, 6),
            "calibrated_ece": round(self.calibrated_ece, 6),
            "optimal_temperature": round(self.optimal_temperature, 6),
            "sample_count": self.sample_count,
            "num_bins": self.num_bins,
        }


@dataclass(frozen=True)
class CalibrationPoolResult:
    """Complete IPS calibration, Decimal unity verification, and OOD verdict."""

    request_id: str
    config_hash: str
    status: CalibrationStatus
    is_ood: bool
    reject_reason: str | None
    helmholtz_free_energy: float
    ood_energy_threshold: float
    temperature: float
    decimal_prob_sum: Decimal
    candidates: tuple[CalibratedBaseCandidate, ...]
    cache_hit: bool = False
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "status": self.status.value,
            "is_ood": self.is_ood,
            "reject_reason": self.reject_reason,
            "helmholtz_free_energy": round(self.helmholtz_free_energy, 6),
            "ood_energy_threshold": round(self.ood_energy_threshold, 6),
            "temperature": round(self.temperature, 6),
            "decimal_prob_sum": str(self.decimal_prob_sum),
            "cache_hit": self.cache_hit,
            "candidate_count": len(self.candidates),
            "candidates": [c.to_dict() for c in self.candidates],
            "diagnostics": self.diagnostics,
        }
