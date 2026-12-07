"""Data contracts for heterogeneous three-path seed-potato retrieval."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class PoolStatus(str, Enum):
    """Explicit retrieval pool state distinguishing empty inputs from zero matches."""

    OK = "OK"
    EMPTY_CANDIDATE_POOL = "EMPTY_CANDIDATE_POOL"
    ZERO_MATCH_RECALL = "ZERO_MATCH_RECALL"
    NO_AVAILABLE_STOCK = "NO_AVAILABLE_STOCK"


@dataclass(frozen=True)
class SeedTuberBaseRecord:
    """Registered virus-free seed-potato production base and cold-storage lot."""

    base_id: str
    base_name: str
    zone_code: str
    province: str
    variety: str
    variety_aliases: tuple[str, ...]
    generation: str
    trait_tags: tuple[str, ...]
    altitude_m: float
    cold_tolerance_c: float
    maturity_days: float
    starch_pct: float
    latitude: float
    longitude: float
    available_bags: int
    virus_rate_pct: float
    cellar_temp_c: float
    corridor_temp_c: float
    exposure_position: int
    logged_propensity: float
    historical_fulfill_rate: float = 0.95

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SeedTuberBaseRecord":
        return cls(
            base_id=str(raw["base_id"]),
            base_name=str(raw["base_name"]),
            zone_code=str(raw["zone_code"]).upper(),
            province=str(raw.get("province", "")),
            variety=str(raw["variety"]),
            variety_aliases=tuple(str(a) for a in raw.get("variety_aliases", ())),
            generation=str(raw["generation"]).upper(),
            trait_tags=tuple(str(t) for t in raw.get("trait_tags", ())),
            altitude_m=float(raw["altitude_m"]),
            cold_tolerance_c=float(raw["cold_tolerance_c"]),
            maturity_days=float(raw.get("maturity_days", 105.0)),
            starch_pct=float(raw.get("starch_pct", 16.5)),
            latitude=float(raw["latitude"]),
            longitude=float(raw["longitude"]),
            available_bags=int(raw.get("available_bags", 0)),
            virus_rate_pct=float(raw.get("virus_rate_pct", 0.5)),
            cellar_temp_c=float(raw.get("cellar_temp_c", 2.5)),
            corridor_temp_c=float(raw.get("corridor_temp_c", 3.0)),
            exposure_position=int(raw.get("exposure_position", 5)),
            logged_propensity=float(raw.get("logged_propensity", 0.2)),
            historical_fulfill_rate=float(raw.get("historical_fulfill_rate", 0.95)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_id": self.base_id,
            "base_name": self.base_name,
            "zone_code": self.zone_code,
            "province": self.province,
            "variety": self.variety,
            "variety_aliases": list(self.variety_aliases),
            "generation": self.generation,
            "trait_tags": list(self.trait_tags),
            "altitude_m": self.altitude_m,
            "cold_tolerance_c": self.cold_tolerance_c,
            "maturity_days": self.maturity_days,
            "starch_pct": self.starch_pct,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "available_bags": self.available_bags,
            "virus_rate_pct": self.virus_rate_pct,
            "cellar_temp_c": self.cellar_temp_c,
            "corridor_temp_c": self.corridor_temp_c,
            "exposure_position": self.exposure_position,
            "logged_propensity": self.logged_propensity,
            "historical_fulfill_rate": self.historical_fulfill_rate,
        }


@dataclass(frozen=True)
class BaseCandidateHit:
    """Fused candidate base emitted by the three-path retrieval stage."""

    base: SeedTuberBaseRecord
    raw_path_scores: dict[str, float]
    quantile_scores: dict[str, float]
    rrf_scores: dict[str, float]
    z_scores: dict[str, float]
    fused_score: float
    fused_rank: int
    distance_km: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_id": self.base.base_id,
            "base_name": self.base.base_name,
            "zone_code": self.base.zone_code,
            "variety": self.base.variety,
            "generation": self.base.generation,
            "available_bags": self.base.available_bags,
            "exposure_position": self.base.exposure_position,
            "logged_propensity": self.base.logged_propensity,
            "raw_path_scores": {k: round(v, 6) for k, v in self.raw_path_scores.items()},
            "quantile_scores": {k: round(v, 6) for k, v in self.quantile_scores.items()},
            "rrf_scores": {k: round(v, 6) for k, v in self.rrf_scores.items()},
            "z_scores": {k: round(v, 6) for k, v in self.z_scores.items()},
            "fused_score": round(self.fused_score, 6),
            "fused_rank": self.fused_rank,
            "distance_km": round(self.distance_km, 3),
        }


@dataclass(frozen=True)
class RecallEvaluationSummary:
    """Zero-division-safe offline evaluation metrics for recall hit sets."""

    ndcg_at_k: float
    mrr: float
    recall_at_k: float
    empty_positive_queries: int
    evaluated_k: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "mrr": round(self.mrr, 6),
            "recall_at_k": round(self.recall_at_k, 6),
            "empty_positive_queries": self.empty_positive_queries,
            "evaluated_k": self.evaluated_k,
        }


@dataclass(frozen=True)
class MultiPathRecallResult:
    """Complete output of three-path recall and score-calibrated fusion."""

    request_id: str
    pool_status: PoolStatus
    hits: tuple[BaseCandidateHit, ...]
    candidate_count: int
    active_stock_count: int
    path_stats: dict[str, dict[str, float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "pool_status": self.pool_status.value,
            "candidate_count": self.candidate_count,
            "active_stock_count": self.active_stock_count,
            "path_stats": self.path_stats,
            "hits": [h.to_dict() for h in self.hits],
        }
