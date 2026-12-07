"""Public facade service for quarantine gate evaluation and intercept ticketing."""

from __future__ import annotations

from typing import Any

from seed_potato_recall.base_multi_hit.contracts import BaseCandidateHit
from seed_potato_recall.blight_ban_gate.contracts import GateDecisionSummary
from seed_potato_recall.blight_ban_gate.embargo_arbiter import evaluate_candidate_pool
from seed_potato_recall.core import ConfigCacheRegistry, ValidationError
from seed_potato_recall.quarantine_vault.contracts import QuarantineRule, QuarantineSnapshot
from seed_potato_recall.quarantine_vault.service import QuarantineVaultService
from seed_potato_recall.tuber_query_prep.contracts import NormalizedTuberQuery


class BlightBanGateService:
    """Evaluates recalled seed-potato bases against active quarantine rules."""

    def __init__(
        self,
        *,
        vault_service: QuarantineVaultService | None = None,
        cache_registry: ConfigCacheRegistry | None = None,
    ) -> None:
        self.vault_service = vault_service
        self.cache_registry = cache_registry
        if self.cache_registry is not None:
            self.cache_registry.register_module("blight_ban_gate")

    def evaluate(
        self,
        query: NormalizedTuberQuery,
        hits: tuple[BaseCandidateHit, ...] | list[BaseCandidateHit],
        *,
        snapshot: QuarantineSnapshot | None = None,
    ) -> GateDecisionSummary:
        """Arbitrate quarantine and frost embargo rules for candidate bases."""
        active = snapshot
        if active is None:
            if self.vault_service is None:
                raise ValidationError(
                    "ERR_VAULT_NOT_CONFIGURED",
                    "Either an active snapshot or vault_service must be provided",
                )
            active = self.vault_service.get_active_snapshot()

        return evaluate_candidate_pool(
            query,
            hits,
            rules=active.rules,
            config_hash=active.config_hash,
            snapshot_version=active.version,
            cache_registry=self.cache_registry,
        )

    def evaluate_with_raw_rules(
        self,
        query: NormalizedTuberQuery,
        hits: tuple[BaseCandidateHit, ...] | list[BaseCandidateHit],
        raw_rules: list[dict[str, Any] | QuarantineRule],
        *,
        config_hash: str,
        snapshot_version: int = 1,
    ) -> GateDecisionSummary:
        """Evaluate candidate bases directly against an explicit list of rule specs."""
        parsed = tuple(
            r if isinstance(r, QuarantineRule) else QuarantineRule.from_dict(r) for r in raw_rules
        )
        return evaluate_candidate_pool(
            query,
            hits,
            rules=parsed,
            config_hash=config_hash,
            snapshot_version=snapshot_version,
            cache_registry=self.cache_registry,
        )

    @staticmethod
    def summarize_conflicts(summary: GateDecisionSummary) -> dict[str, Any]:
        """Build a concise breakdown of winning rules versus shadowed lower-priority rules."""
        conflicts = [
            {
                "base_id": v.base_id,
                "winning_rule_id": v.winning_rule_id,
                "winning_category": v.category,
                "winning_priority": v.priority,
                "shadowed_rule_ids": list(v.shadowed_rule_ids),
            }
            for v in summary.verdicts
            if v.shadowed_rule_ids
        ]
        return {
            "request_id": summary.request_id,
            "config_hash": summary.config_hash,
            "conflict_count": len(conflicts),
            "conflicts": conflicts,
        }
