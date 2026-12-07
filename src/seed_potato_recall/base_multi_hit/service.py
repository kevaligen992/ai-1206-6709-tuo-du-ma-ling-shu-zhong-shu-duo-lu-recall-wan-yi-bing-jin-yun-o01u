"""Public facade service for three-path heterogeneous seed-potato base recall."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from seed_potato_recall.base_multi_hit.contracts import (
    BaseCandidateHit,
    MultiPathRecallResult,
    RecallEvaluationSummary,
    SeedTuberBaseRecord,
)
from seed_potato_recall.base_multi_hit.hybrid_retriever import (
    PATH_AGRONOMIC,
    PATH_CLIMATE,
    PATH_PROXIMITY,
    evaluate_recall_metrics,
    run_multi_path_recall,
)
from seed_potato_recall.core import ValidationError
from seed_potato_recall.tuber_query_prep.contracts import NormalizedTuberQuery


class BaseMultiHitService:
    """Executes calibrated three-path retrieval over registered seed-potato bases."""

    def __init__(
        self,
        *,
        path_weights: dict[str, float] | None = None,
        rrf_k: int = 30,
        quantile_blend_alpha: float = 0.55,
        proximity_decay_km: float = 650.0,
        top_k: int = 12,
    ) -> None:
        self.path_weights = path_weights or {
            PATH_AGRONOMIC: 0.42,
            PATH_CLIMATE: 0.34,
            PATH_PROXIMITY: 0.24,
        }
        self.rrf_k = rrf_k
        self.quantile_blend_alpha = quantile_blend_alpha
        self.proximity_decay_km = proximity_decay_km
        self.top_k = top_k

    @classmethod
    def from_policy_file(cls, policy_path: str | Path) -> "BaseMultiHitService":
        """Construct retrieval service from policy JSON configuration."""
        path = Path(policy_path)
        if not path.is_file():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        ret = data.get("retrieval", {})
        return cls(
            path_weights=ret.get("path_weights"),
            rrf_k=int(ret.get("rrf_k", 30)),
            quantile_blend_alpha=float(ret.get("quantile_blend_alpha", 0.55)),
            proximity_decay_km=float(ret.get("proximity_decay_km", 650.0)),
            top_k=int(ret.get("top_k", 12)),
        )

    @staticmethod
    def load_bases_from_file(bases_path: str | Path) -> list[SeedTuberBaseRecord]:
        """Load certified seed-potato bases from a JSON registry file."""
        path = Path(bases_path)
        if not path.is_file():
            raise ValidationError("ERR_BASES_FILE_MISSING", f"Seed base registry not found: {path}")
        raw_list = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw_list, list):
            raise ValidationError("ERR_INVALID_BASES_FILE", "Seed base registry JSON must be a list")
        return [SeedTuberBaseRecord.from_dict(item) for item in raw_list]

    def recall(
        self,
        query: NormalizedTuberQuery,
        bases: list[SeedTuberBaseRecord] | list[dict[str, Any]],
        *,
        path_score_multipliers: dict[str, float] | None = None,
    ) -> MultiPathRecallResult:
        """Run three-path recall and calibrated quantile/RRF fusion."""
        records = [
            item if isinstance(item, SeedTuberBaseRecord) else SeedTuberBaseRecord.from_dict(item)
            for item in bases
        ]
        return run_multi_path_recall(
            query,
            records,
            path_weights=self.path_weights,
            rrf_k=self.rrf_k,
            quantile_blend_alpha=self.quantile_blend_alpha,
            proximity_decay_km=self.proximity_decay_km,
            top_k=self.top_k,
            path_score_multipliers=path_score_multipliers,
        )

    def evaluate(
        self,
        hits: tuple[BaseCandidateHit, ...] | list[BaseCandidateHit],
        relevant_base_ids: set[str],
        *,
        k: int = 10,
    ) -> RecallEvaluationSummary:
        """Evaluate recall quality safely including zero-positive-label cases."""
        return evaluate_recall_metrics(hits, relevant_base_ids, k=k)
