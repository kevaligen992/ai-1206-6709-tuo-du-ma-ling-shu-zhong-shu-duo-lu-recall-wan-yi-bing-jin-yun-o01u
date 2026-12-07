"""Public facade service for optimistic-locked quarantine rule management."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from seed_potato_recall.core import ConfigCacheRegistry, TuberWalStore, ValidationError
from seed_potato_recall.quarantine_vault.contracts import (
    QuarantineRule,
    QuarantineSnapshot,
    VaultMutationResult,
)
from seed_potato_recall.quarantine_vault.vault_manager import QuarantineVaultManager


class QuarantineVaultService:
    """High-level service managing quarantine rule publish, rollback, and config_hash state."""

    def __init__(
        self,
        store: TuberWalStore,
        cache_registry: ConfigCacheRegistry,
        *,
        initial_rules_path: str | Path | None = None,
    ) -> None:
        self.store = store
        self.cache_registry = cache_registry
        self._manager = QuarantineVaultManager(store, cache_registry)
        if initial_rules_path is not None:
            self.seed_from_file(initial_rules_path)

    def seed_from_file(self, rules_path: str | Path) -> QuarantineSnapshot:
        """Seed initial quarantine rule snapshot from JSON file if vault is empty."""
        path = Path(rules_path)
        if not path.is_file():
            raise ValidationError("ERR_RULES_FILE_MISSING", f"Quarantine rules file not found: {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        rules = payload.get("rules", []) if isinstance(payload, dict) else payload
        actor = str(payload.get("published_by", "phytosanitary-center")) if isinstance(payload, dict) else "system"
        return self._manager.ensure_seeded(rules, actor=actor, reason="initial baseline load")

    def seed_rules(self, rules: list[dict[str, Any] | QuarantineRule], *, actor: str = "system") -> QuarantineSnapshot:
        """Seed initial rules directly from in-memory rule payloads."""
        return self._manager.ensure_seeded(rules, actor=actor)

    def get_active_snapshot(self) -> QuarantineSnapshot:
        """Return currently active quarantine rules and canonical config_hash."""
        return self._manager.active_snapshot()

    def publish_rules(
        self,
        rules: list[dict[str, Any] | QuarantineRule],
        *,
        expected_version: int,
        actor: str = "quarantine-operator",
        reason: str = "quarantine policy update",
        strict_readonly: bool = False,
    ) -> VaultMutationResult:
        """Publish updated rules under optimistic version lock and invalidate caches."""
        return self._manager.publish(
            rules,
            expected_version=expected_version,
            actor=actor,
            reason=reason,
            strict_readonly=strict_readonly,
        )

    def rollback_rules(
        self,
        *,
        target_version: int,
        expected_version: int,
        actor: str = "quarantine-operator",
        reason: str = "rollback quarantine rules",
        strict_readonly: bool = False,
    ) -> VaultMutationResult:
        """Roll back active rules to target_version under optimistic version lock."""
        return self._manager.rollback(
            target_version=target_version,
            expected_version=expected_version,
            actor=actor,
            reason=reason,
            strict_readonly=strict_readonly,
        )

    def list_history(self) -> list[dict[str, Any]]:
        """List version history metadata across all committed quarantine snapshots."""
        return self._manager.history()
