"""Rule validation, canonical hashing, cycle checking, and WAL vault operations."""

from __future__ import annotations

from typing import Any

from seed_potato_recall.core import (
    ConfigCacheRegistry,
    CycleDetectedError,
    TuberWalStore,
    ValidationError,
    compute_config_hash,
    detect_dependency_cycle,
    utc_parse_iso,
)
from seed_potato_recall.quarantine_vault.contracts import (
    ALLOWED_RULE_ACTIONS,
    PRIORITY_WEIGHTS,
    QuarantineRule,
    QuarantineSnapshot,
    VaultMutationResult,
)


def validate_rule_set(raw_rules: list[dict[str, Any] | QuarantineRule]) -> tuple[QuarantineRule, ...]:
    """Validate rule schema, half-open UTC bounds, uniqueness, and supersession DAG."""
    if not isinstance(raw_rules, list) or not raw_rules:
        raise ValidationError("ERR_EMPTY_RULE_SET", "At least one quarantine rule must be provided")

    parsed: list[QuarantineRule] = []
    seen_ids: set[str] = set()
    for item in raw_rules:
        rule = item if isinstance(item, QuarantineRule) else QuarantineRule.from_dict(item)
        if not rule.rule_id:
            raise ValidationError("ERR_INVALID_RULE", "Every quarantine rule must specify rule_id")
        if rule.rule_id in seen_ids:
            raise ValidationError("ERR_DUPLICATE_RULE_ID", f"Duplicate rule_id '{rule.rule_id}'")
        seen_ids.add(rule.rule_id)

        if rule.category not in PRIORITY_WEIGHTS:
            raise ValidationError(
                "ERR_INVALID_RULE_CATEGORY",
                f"Rule '{rule.rule_id}' has unsupported category '{rule.category}'",
            )
        if rule.action not in ALLOWED_RULE_ACTIONS:
            raise ValidationError(
                "ERR_INVALID_RULE_ACTION",
                f"Rule '{rule.rule_id}' has unsupported action '{rule.action}'",
            )
        if not rule.target_zones:
            raise ValidationError("ERR_INVALID_RULE", f"Rule '{rule.rule_id}' must declare target_zones")
        if not rule.affected_generations:
            raise ValidationError("ERR_INVALID_RULE", f"Rule '{rule.rule_id}' must declare affected_generations")
        if not rule.reason_code:
            raise ValidationError("ERR_INVALID_RULE", f"Rule '{rule.rule_id}' must declare reason_code")

        start_dt = utc_parse_iso(rule.effective_from)
        end_dt = utc_parse_iso(rule.effective_to)
        if end_dt <= start_dt:
            raise ValidationError(
                "ERR_INVALID_INTERVAL",
                f"Rule '{rule.rule_id}' effective_to must be strictly after effective_from",
            )
        parsed.append(rule)

    adjacency = {r.rule_id: list(r.supersedes) for r in parsed if r.supersedes}
    cycle = detect_dependency_cycle(adjacency)
    if cycle is not None:
        raise CycleDetectedError(cycle)

    canonical_sorted = sorted(parsed, key=lambda r: (-r.priority, r.rule_id))
    return tuple(canonical_sorted)


def compute_rules_config_hash(rules: tuple[QuarantineRule, ...]) -> str:
    """Compute canonical SHA-256 config_hash independent of input rule array ordering."""
    canonical_dicts = [r.to_dict() for r in sorted(rules, key=lambda r: (-r.priority, r.rule_id))]
    return compute_config_hash({"rules": canonical_dicts})


class QuarantineVaultManager:
    """Manages versioned quarantine snapshots and propagates config_hash invalidations."""

    def __init__(self, store: TuberWalStore, cache_registry: ConfigCacheRegistry) -> None:
        self.store = store
        self.cache_registry = cache_registry

    def ensure_seeded(
        self,
        initial_rules: list[dict[str, Any] | QuarantineRule],
        *,
        actor: str = "system-bootstrap",
        reason: str = "initial phytosanitary baseline",
    ) -> QuarantineSnapshot:
        """Ensure an active snapshot exists in SQLite WAL and synchronize cache_registry."""
        existing = self.store.get_active_snapshot()
        if existing is None:
            validated = validate_rule_set(initial_rules)
            cfg_hash = compute_rules_config_hash(validated)
            existing = self.store.seed_initial_snapshot(
                version=1,
                config_hash=cfg_hash,
                rules=[r.to_dict() for r in validated],
                actor=actor,
                reason=reason,
            )
        self.cache_registry.invalidate_on_hash_change(existing["config_hash"])
        return self._to_snapshot(existing)

    def active_snapshot(self) -> QuarantineSnapshot:
        """Return currently active quarantine snapshot."""
        snap = self.store.get_active_snapshot()
        if snap is None:
            raise ValidationError("ERR_VAULT_UNINITIALIZED", "No active quarantine snapshot exists")
        self.cache_registry.invalidate_on_hash_change(snap["config_hash"])
        return self._to_snapshot(snap)

    def publish(
        self,
        raw_rules: list[dict[str, Any] | QuarantineRule],
        *,
        expected_version: int,
        actor: str,
        reason: str,
        strict_readonly: bool = False,
    ) -> VaultMutationResult:
        """Publish a new quarantine snapshot using BEGIN IMMEDIATE optimistic locking."""
        validated = validate_rule_set(raw_rules)
        cfg_hash = compute_rules_config_hash(validated)
        committed = self.store.commit_optimistic_snapshot(
            expected_version=expected_version,
            rules=[r.to_dict() for r in validated],
            config_hash=cfg_hash,
            actor=actor,
            reason=reason,
            action="PUBLISH",
            strict_readonly=strict_readonly,
        )
        invalidation = self.cache_registry.invalidate_on_hash_change(cfg_hash)
        return VaultMutationResult(
            action="PUBLISH",
            version=committed["version"],
            previous_version=committed["previous_version"],
            config_hash=cfg_hash,
            rules=validated,
            invalidation=invalidation,
            read_only_fallback=bool(committed.get("read_only_fallback", False)),
        )

    def rollback(
        self,
        *,
        target_version: int,
        expected_version: int,
        actor: str,
        reason: str,
        strict_readonly: bool = False,
    ) -> VaultMutationResult:
        """Roll back to a prior snapshot version under optimistic version control."""
        target = self.store.get_snapshot_by_version(target_version)
        if target is None:
            raise ValidationError(
                "ERR_VERSION_NOT_FOUND",
                f"Target quarantine snapshot version {target_version} does not exist",
            )
        validated = validate_rule_set(target["rules"])
        cfg_hash = compute_rules_config_hash(validated)
        committed = self.store.commit_optimistic_snapshot(
            expected_version=expected_version,
            rules=[r.to_dict() for r in validated],
            config_hash=cfg_hash,
            actor=actor,
            reason=reason or f"rollback to version {target_version}",
            action="ROLLBACK",
            strict_readonly=strict_readonly,
        )
        invalidation = self.cache_registry.invalidate_on_hash_change(cfg_hash)
        return VaultMutationResult(
            action="ROLLBACK",
            version=committed["version"],
            previous_version=committed["previous_version"],
            config_hash=cfg_hash,
            rules=validated,
            invalidation=invalidation,
            read_only_fallback=bool(committed.get("read_only_fallback", False)),
        )

    def history(self) -> list[dict[str, Any]]:
        """Return ordered history of all committed quarantine snapshots."""
        return self.store.list_snapshots()

    @staticmethod
    def _to_snapshot(raw: dict[str, Any]) -> QuarantineSnapshot:
        rules = tuple(QuarantineRule.from_dict(r) for r in raw["rules"])
        return QuarantineSnapshot(
            version=int(raw["version"]),
            config_hash=str(raw["config_hash"]),
            rules=rules,
            actor=str(raw["actor"]),
            reason=str(raw["reason"]),
            created_at_utc=str(raw["created_at_utc"]),
        )
