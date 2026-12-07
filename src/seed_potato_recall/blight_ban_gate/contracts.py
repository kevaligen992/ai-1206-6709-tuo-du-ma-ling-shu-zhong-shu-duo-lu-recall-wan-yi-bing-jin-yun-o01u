"""Data contracts for quarantine gate verdicts and intercept tickets."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from seed_potato_recall.base_multi_hit.contracts import BaseCandidateHit


@dataclass(frozen=True)
class QuarantineInterceptTicket:
    """Formal phytosanitary or frost-embargo intercept ticket for a blocked base."""

    ticket_id: str
    base_id: str
    base_name: str
    zone_code: str
    destination_region: str
    winning_rule_id: str
    category: str
    priority: int
    reason_code: str
    shadowed_rule_ids: tuple[str, ...]
    conflict_notes: str
    config_hash: str
    evaluated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "base_id": self.base_id,
            "base_name": self.base_name,
            "zone_code": self.zone_code,
            "destination_region": self.destination_region,
            "winning_rule_id": self.winning_rule_id,
            "category": self.category,
            "priority": self.priority,
            "reason_code": self.reason_code,
            "shadowed_rule_ids": list(self.shadowed_rule_ids),
            "conflict_notes": self.conflict_notes,
            "config_hash": self.config_hash,
            "evaluated_at_utc": self.evaluated_at_utc,
        }


@dataclass(frozen=True)
class QuarantineGateVerdict:
    """Per-candidate arbitration output recording winning rule and shadowed conflicts."""

    base_id: str
    allowed: bool
    winning_rule_id: str
    category: str
    priority: int
    reason_code: str
    matched_rule_ids: tuple[str, ...]
    shadowed_rule_ids: tuple[str, ...]
    config_hash: str
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_id": self.base_id,
            "allowed": self.allowed,
            "winning_rule_id": self.winning_rule_id,
            "category": self.category,
            "priority": self.priority,
            "reason_code": self.reason_code,
            "matched_rule_ids": list(self.matched_rule_ids),
            "shadowed_rule_ids": list(self.shadowed_rule_ids),
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class GateDecisionSummary:
    """Partitioned eligible candidates, emitted intercept tickets, and conflict report."""

    request_id: str
    config_hash: str
    snapshot_version: int
    eligible_hits: tuple[BaseCandidateHit, ...]
    intercept_tickets: tuple[QuarantineInterceptTicket, ...]
    verdicts: tuple[QuarantineGateVerdict, ...]
    cache_hits: int = 0
    cache_misses: int = 0
    conflict_count: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "snapshot_version": self.snapshot_version,
            "eligible_count": len(self.eligible_hits),
            "intercepted_count": len(self.intercept_tickets),
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "conflict_count": self.conflict_count,
            "eligible_base_ids": [h.base.base_id for h in self.eligible_hits],
            "intercept_tickets": [t.to_dict() for t in self.intercept_tickets],
            "verdicts": [v.to_dict() for v in self.verdicts],
        }
