"""Public facade service for cooperative seed-potato query preparation."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from seed_potato_recall.core import SeedPotatoError, ValidationError
from seed_potato_recall.tuber_query_prep.contracts import (
    TONNES_PER_BAG,
    NormalizedTuberQuery,
    TuberQueryInput,
)
from seed_potato_recall.tuber_query_prep.query_parser import (
    DEFAULT_DOMAIN_VOCABULARY,
    parse_and_normalize_query,
)


class TuberQueryPrepService:
    """Validates cooperative seed-potato queries and produces normalized retrieval contracts."""

    def __init__(
        self,
        *,
        domain_vocabulary: tuple[str, ...] = DEFAULT_DOMAIN_VOCABULARY,
        tonnes_per_bag: Decimal = TONNES_PER_BAG,
    ) -> None:
        self.domain_vocabulary = tuple(domain_vocabulary)
        self.tonnes_per_bag = tonnes_per_bag

    @classmethod
    def from_policy_file(cls, policy_path: str | Path) -> "TuberQueryPrepService":
        """Load domain vocabulary and bag-to-tonne ratio from a policy JSON file."""
        path = Path(policy_path)
        if not path.is_file():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        vocab = tuple(str(v) for v in data.get("domain_vocabulary", DEFAULT_DOMAIN_VOCABULARY))
        tonnes = Decimal(str(data.get("tonnes_per_bag", str(TONNES_PER_BAG))))
        return cls(domain_vocabulary=vocab, tonnes_per_bag=tonnes)

    def prepare(self, payload: dict[str, Any] | TuberQueryInput) -> NormalizedTuberQuery:
        """Validate and normalize a single cooperative retrieval request."""
        return parse_and_normalize_query(
            payload,
            domain_vocabulary=self.domain_vocabulary,
            tonnes_per_bag=self.tonnes_per_bag,
        )

    def prepare_batch(self, payloads: list[dict[str, Any] | TuberQueryInput]) -> list[NormalizedTuberQuery]:
        """Validate and normalize a batch of cooperative requests deterministically."""
        if not isinstance(payloads, list):
            raise ValidationError("ERR_INVALID_PAYLOAD", "Batch payloads must be provided as a list")
        return [self.prepare(item) for item in payloads]

    def validate_batch_partitioned(
        self, payloads: list[dict[str, Any]]
    ) -> dict[str, list[dict[str, Any]]]:
        """Partition a batch into normalized queries and structured rejection diagnostics."""
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for idx, item in enumerate(payloads):
            try:
                normalized = self.prepare(item)
                accepted.append(normalized.to_dict())
            except SeedPotatoError as exc:
                rejected.append(
                    {
                        "index": idx,
                        "request_id": item.get("request_id") if isinstance(item, dict) else None,
                        **exc.to_dict(),
                    }
                )
        return {"accepted": accepted, "rejected": rejected}

    def explain_features(self, query: NormalizedTuberQuery) -> dict[str, Any]:
        """Return an inspection dictionary summarizing extracted tokens and climate dimensions."""
        return {
            "request_id": query.request_id,
            "variety": query.variety,
            "generation": query.generation,
            "token_count": len(query.lexical_tokens),
            "domain_overlap_ratio": round(query.domain_overlap_ratio, 6),
            "climate_dimensions": {
                "altitude_norm": round(query.climate_vector[0], 6),
                "cold_tolerance_norm": round(query.climate_vector[1], 6),
                "maturity_norm": round(query.climate_vector[2], 6),
                "starch_norm": round(query.climate_vector[3], 6),
            },
            "warnings": list(query.warnings),
        }
