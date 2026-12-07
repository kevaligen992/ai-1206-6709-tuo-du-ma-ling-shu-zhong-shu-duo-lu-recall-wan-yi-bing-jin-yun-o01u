"""Data contracts for cooperative seed-potato retrieval requests."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

ALLOWED_GENERATIONS: tuple[str, ...] = ("G0", "G1", "G2")
BAG_WEIGHT_KG = Decimal("50")
TONNES_PER_BAG = Decimal("0.050")


@dataclass(frozen=True)
class TuberQueryInput:
    """Raw cooperative request schema before validation and feature scaling."""

    request_id: str
    cooperative_id: str
    variety: str
    generation: str
    cold_tolerance_min_c: float
    planting_altitude_m: float
    destination_region: str
    latitude: float
    longitude: float
    requested_at: str
    target_bags: int | None = None
    target_tonnage: float | str | Decimal | None = None
    trait_tags: tuple[str, ...] = ()
    query_text: str = ""
    strict_variety_match: bool = False
    preferred_maturity_days: float = 105.0
    preferred_starch_pct: float = 16.5

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TuberQueryInput":
        """Construct a TuberQueryInput from a raw JSON payload mapping."""
        if not isinstance(raw, dict):
            raise TypeError("Request payload must be a JSON object")
        tags_raw = raw.get("trait_tags") or ()
        if isinstance(tags_raw, str):
            tags = tuple(part.strip() for part in tags_raw.split(",") if part.strip())
        elif isinstance(tags_raw, (list, tuple)):
            tags = tuple(str(item).strip() for item in tags_raw if str(item).strip())
        else:
            tags = ()
        return cls(
            request_id=str(raw.get("request_id", "")).strip(),
            cooperative_id=str(raw.get("cooperative_id", "")).strip(),
            variety=str(raw.get("variety", "")).strip(),
            generation=str(raw.get("generation", "")).strip().upper(),
            cold_tolerance_min_c=raw.get("cold_tolerance_min_c"),  # validated in parser
            planting_altitude_m=raw.get("planting_altitude_m"),
            destination_region=str(raw.get("destination_region", "")).strip().upper(),
            latitude=raw.get("latitude"),
            longitude=raw.get("longitude"),
            requested_at=str(raw.get("requested_at", "")).strip(),
            target_bags=raw.get("target_bags"),
            target_tonnage=raw.get("target_tonnage"),
            trait_tags=tags,
            query_text=str(raw.get("query_text", "")).strip(),
            strict_variety_match=bool(raw.get("strict_variety_match", False)),
            preferred_maturity_days=raw.get("preferred_maturity_days", 105.0),
            preferred_starch_pct=raw.get("preferred_starch_pct", 16.5),
        )


@dataclass(frozen=True)
class NormalizedTuberQuery:
    """Validated, UTC-normalized, and feature-vectorized cooperative query."""

    request_id: str
    cooperative_id: str
    variety: str
    generation: str
    cold_tolerance_min_c: float
    planting_altitude_m: float
    target_bags: int
    target_tonnage: Decimal
    destination_region: str
    latitude: float
    longitude: float
    requested_at_utc: str
    trait_tags: tuple[str, ...]
    query_text: str
    lexical_tokens: tuple[str, ...]
    climate_vector: tuple[float, float, float, float]
    domain_overlap_ratio: float
    strict_variety_match: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "cooperative_id": self.cooperative_id,
            "variety": self.variety,
            "generation": self.generation,
            "cold_tolerance_min_c": self.cold_tolerance_min_c,
            "planting_altitude_m": self.planting_altitude_m,
            "target_bags": self.target_bags,
            "target_tonnage": str(self.target_tonnage),
            "destination_region": self.destination_region,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "requested_at_utc": self.requested_at_utc,
            "trait_tags": list(self.trait_tags),
            "query_text": self.query_text,
            "lexical_tokens": list(self.lexical_tokens),
            "climate_vector": [round(v, 6) for v in self.climate_vector],
            "domain_overlap_ratio": round(self.domain_overlap_ratio, 6),
            "strict_variety_match": self.strict_variety_match,
            "warnings": list(self.warnings),
        }
