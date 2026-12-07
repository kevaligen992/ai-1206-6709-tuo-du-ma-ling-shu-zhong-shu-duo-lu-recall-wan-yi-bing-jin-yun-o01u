"""Data contracts for versioned phytosanitary quarantine and frost-embargo rules."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PRIORITY_WEIGHTS: dict[str, int] = {
    "late_blight_ban": 400,
    "frost_embargo": 300,
    "virus_threshold": 200,
    "default": 100,
}

ALLOWED_RULE_ACTIONS: tuple[str, ...] = ("BLOCK", "BLOCK_ON_EXCEED", "ALLOW_WITH_CERT")


@dataclass(frozen=True)
class QuarantineRule:
    """Single phytosanitary or frost-corridor embargo rule with UTC half-open window."""

    rule_id: str
    category: str
    target_zones: tuple[str, ...]
    affected_generations: tuple[str, ...]
    action: str
    reason_code: str
    effective_from: str
    effective_to: str
    max_virus_rate_pct: float | None = None
    min_corridor_temp_c: float | None = None
    supersedes: tuple[str, ...] = ()
    notes: str = ""

    @property
    def priority(self) -> int:
        return PRIORITY_WEIGHTS.get(self.category, 0)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "QuarantineRule":
        zones = tuple(str(z).strip().upper() for z in raw.get("target_zones", ()) if str(z).strip())
        gens = tuple(str(g).strip().upper() for g in raw.get("affected_generations", ()) if str(g).strip())
        supersedes = tuple(str(s).strip() for s in raw.get("supersedes", ()) if str(s).strip())
        max_v = raw.get("max_virus_rate_pct")
        min_t = raw.get("min_corridor_temp_c")
        return cls(
            rule_id=str(raw.get("rule_id", "")).strip(),
            category=str(raw.get("category", "")).strip().lower(),
            target_zones=zones,
            affected_generations=gens,
            action=str(raw.get("action", "")).strip().upper(),
            reason_code=str(raw.get("reason_code", "")).strip(),
            effective_from=str(raw.get("effective_from", "")).strip(),
            effective_to=str(raw.get("effective_to", "")).strip(),
            max_virus_rate_pct=float(max_v) if max_v is not None else None,
            min_corridor_temp_c=float(min_t) if min_t is not None else None,
            supersedes=supersedes,
            notes=str(raw.get("notes", "")).strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "priority": self.priority,
            "target_zones": list(self.target_zones),
            "affected_generations": list(self.affected_generations),
            "action": self.action,
            "reason_code": self.reason_code,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "max_virus_rate_pct": self.max_virus_rate_pct,
            "min_corridor_temp_c": self.min_corridor_temp_c,
            "supersedes": list(self.supersedes),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class QuarantineSnapshot:
    """Immutable active or historical rule snapshot bound to its canonical config_hash."""

    version: int
    config_hash: str
    rules: tuple[QuarantineRule, ...]
    actor: str
    reason: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "config_hash": self.config_hash,
            "actor": self.actor,
            "reason": self.reason,
            "created_at_utc": self.created_at_utc,
            "rule_count": len(self.rules),
            "rules": [r.to_dict() for r in self.rules],
        }


@dataclass(frozen=True)
class VaultMutationResult:
    """Result of an optimistic-locked quarantine publish or rollback operation."""

    action: str
    version: int
    previous_version: int
    config_hash: str
    rules: tuple[QuarantineRule, ...]
    invalidation: dict[str, Any] = field(default_factory=dict)
    read_only_fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "version": self.version,
            "previous_version": self.previous_version,
            "config_hash": self.config_hash,
            "rule_count": len(self.rules),
            "invalidation": self.invalidation,
            "read_only_fallback": self.read_only_fallback,
            "rules": [r.to_dict() for r in self.rules],
        }
