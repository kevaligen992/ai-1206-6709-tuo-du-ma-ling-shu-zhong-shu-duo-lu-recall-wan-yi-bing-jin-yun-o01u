"""Order dispatch adjudication service: bagged order ledger, scope ruling, and review gate.

The service sits on top of the shared SQLite WAL store and the priority
quarantine arbiter. It owns three append-only ledger tables
(``dispatch_orders`` / ``dispatch_conclusions`` / ``dispatch_reviews``) and
guarantees:

* every conclusion is bound to the active quarantine snapshot
  ``(version, config_hash)`` and the order's business check timestamp;
* stop scope is adjudicated deterministically (whole-order vs line-partial)
  with a conserved reconciliation manifest;
* a rollback/version change that clears a ban never auto-releases a stopped
  line — an explicit APPROVE review is required;
* identical review retries (explicit idempotency key or content fingerprint)
  and identical adjudication retries return the same effective conclusion and
  never append duplicate conclusions/reviews.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from seed_potato_recall.blight_ban_gate.embargo_arbiter import (
    arbitrate_base_against_rules,
    build_intercept_ticket,
)
from seed_potato_recall.base_multi_hit.contracts import SeedTuberBaseRecord
from seed_potato_recall.core import (
    SeedPotatoError,
    TuberWalStore,
    ValidationError,
    canonical_json,
    utc_now_iso,
    utc_parse_iso,
)
from seed_potato_recall.order_dispatch.contracts import (
    REVIEW_DECISIONS,
    LineState,
    NON_DISPATCHABLE_STATES,
    OrderLifecycleStatus,
    OrderStatusView,
    ReconciliationMode,
)
from seed_potato_recall.order_dispatch.scope_arbiter import (
    build_headline,
    build_reconciliation,
    compute_state_fingerprint,
    adjudicate_scope,
    sha12,
)
from seed_potato_recall.quarantine_vault.contracts import QuarantineSnapshot
from seed_potato_recall.quarantine_vault.service import QuarantineVaultService

_BAG_TONNES = Decimal("0.050")
_TONNES_QUANTUM = Decimal("0.001")
_VALID_MODES = {mode.value for mode in ReconciliationMode}


class OrderDispatchService:
    """Register bagged distribution orders and rule-bound shipping conclusions."""

    def __init__(
        self,
        store: TuberWalStore,
        *,
        vault: QuarantineVaultService | None = None,
        bases: list[SeedTuberBaseRecord] | tuple[SeedTuberBaseRecord, ...] | None = None,
    ) -> None:
        self.store = store
        self.vault = vault
        self.bases_by_id: dict[str, SeedTuberBaseRecord] = {
            base.base_id: base for base in (bases or [])
        }

    # ------------------------------------------------------------------
    # Order registration (immutable original manifest from the recall ledger)
    # ------------------------------------------------------------------

    def register_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and persist a bagged, pending-shipment distribution order."""
        if not isinstance(payload, dict):
            raise ValidationError("ERR_ORDER_INVALID_PAYLOAD", "Dispatch order payload must be a JSON object")
        manifest = self._normalize_order(payload)

        existing = self.store.get_dispatch_order(manifest["order_id"])
        if existing is not None:
            if canonical_json(existing["manifest"]) == canonical_json(manifest):
                return existing["manifest"]
            raise SeedPotatoError(
                "ERR_ORDER_CONFLICT",
                f"Dispatch order '{manifest['order_id']}' already exists with a different manifest",
                http_status=409,
                details={"order_id": manifest["order_id"]},
            )

        self.store.save_dispatch_order(
            {
                "order_id": manifest["order_id"],
                "cooperative_id": manifest["cooperative_id"],
                "source_request_id": manifest.get("source_request_id"),
                "warehouse_id": manifest.get("warehouse_id"),
                "order_status": manifest["order_status"],
                "bag_state": manifest["bag_state"],
                "reconciliation_mode": manifest["reconciliation_mode"],
                "check_at_utc": manifest["check_at_utc"],
                "planned_ship_at_utc": manifest.get("planned_ship_at_utc"),
                "destination_region": manifest["destination_region"],
                "line_count": manifest["line_count"],
                "total_bags": manifest["total_bags"],
                "total_tonnes": manifest["total_tonnes"],
                "manifest": manifest,
                "created_at_utc": utc_now_iso(),
            }
        )
        return manifest

    def _normalize_order(self, raw: dict[str, Any]) -> dict[str, Any]:
        order_id = str(raw.get("order_id", "")).strip()
        if not order_id:
            raise ValidationError("ERR_ORDER_ID_REQUIRED", "Every dispatch order must specify order_id")
        cooperative_id = str(raw.get("cooperative_id", "")).strip()
        if not cooperative_id:
            raise ValidationError(
                "ERR_ORDER_COOPERATIVE_REQUIRED",
                f"Dispatch order '{order_id}' must specify cooperative_id",
            )
        destination = str(raw.get("destination_region", "")).strip().upper()
        if not destination:
            raise ValidationError(
                "ERR_ORDER_DESTINATION_REQUIRED",
                f"Dispatch order '{order_id}' must specify destination_region",
            )
        check_at = str(raw.get("check_at_utc", "")).strip()
        if not check_at:
            raise ValidationError(
                "ERR_ORDER_CHECK_TIME_REQUIRED",
                f"Dispatch order '{order_id}' must specify check_at_utc (UTC ISO-8601)",
            )
        # Validates explicit timezone and normalizes; keeps the canonical UTC string.
        check_dt = utc_parse_iso(check_at)
        check_at_norm = check_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")

        planned_raw = raw.get("planned_ship_at_utc")
        planned_norm = None
        if planned_raw:
            planned_norm = (
                utc_parse_iso(str(planned_raw)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            )

        mode = str(raw.get("reconciliation_mode", ReconciliationMode.LINE_MANIFEST.value)).strip().upper()
        if mode not in _VALID_MODES:
            raise ValidationError(
                "ERR_ORDER_INVALID_RECONCILIATION_MODE",
                f"Unknown reconciliation_mode '{mode}' for order '{order_id}'",
                details={"allowed": sorted(_VALID_MODES)},
            )

        raw_lines = raw.get("lines")
        if not isinstance(raw_lines, list) or not raw_lines:
            raise ValidationError(
                "ERR_ORDER_LINES_REQUIRED",
                f"Dispatch order '{order_id}' must contain at least one allocation line",
            )

        lines: list[dict[str, Any]] = []
        seen_line_ids: set[str] = set()
        seen_ranks: set[int] = set()
        total_bags = 0
        total_tonnes = Decimal("0")

        for index, raw_line in enumerate(raw_lines, start=1):
            if not isinstance(raw_line, dict):
                raise ValidationError(
                    "ERR_ORDER_LINE_INVALID",
                    f"Order '{order_id}' line #{index} must be an object",
                )
            base_id = str(raw_line.get("base_id", "")).strip()
            if not base_id:
                raise ValidationError(
                    "ERR_ORDER_LINE_BASE_REQUIRED",
                    f"Order '{order_id}' line #{index} must specify base_id",
                )
            rank = raw_line.get("rank_position", index)
            if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
                raise ValidationError(
                    "ERR_ORDER_LINE_RANK_INVALID",
                    f"Order '{order_id}' line {base_id} requires a positive integer rank_position",
                )
            bags = raw_line.get("allocated_bags")
            if isinstance(bags, bool) or not isinstance(bags, int) or bags < 1:
                raise ValidationError(
                    "ERR_ORDER_LINE_BAGS_INVALID",
                    f"Order '{order_id}' line {base_id} requires positive integer allocated_bags",
                )
            line_id = str(raw_line.get("line_id", "")).strip() or f"{order_id}-L{rank:02d}"
            if line_id in seen_line_ids:
                raise ValidationError("ERR_ORDER_LINE_DUPLICATE", f"Duplicate line_id '{line_id}'")
            if rank in seen_ranks:
                raise ValidationError("ERR_ORDER_RANK_DUPLICATE", f"Duplicate rank_position {rank}")
            seen_line_ids.add(line_id)
            seen_ranks.add(rank)

            expected_tonnes = (Decimal(bags) * _BAG_TONNES).quantize(_TONNES_QUANTUM)
            if raw_line.get("allocated_tonnes") is not None:
                line_tonnes = Decimal(str(raw_line["allocated_tonnes"])).quantize(_TONNES_QUANTUM)
                if line_tonnes != expected_tonnes:
                    raise ValidationError(
                        "ERR_ORDER_TONNAGE_MISMATCH",
                        f"Line {line_id}: {bags} bags must equal {expected_tonnes}t, got {line_tonnes}t",
                    )
            else:
                line_tonnes = expected_tonnes

            base = self.bases_by_id.get(base_id)
            if base is None and isinstance(raw_line.get("base_snapshot"), dict):
                base = SeedTuberBaseRecord.from_dict(raw_line["base_snapshot"])
            if base is None:
                raise ValidationError(
                    "ERR_ORDER_LINE_BASE_UNKNOWN",
                    f"Order '{order_id}' line {line_id}: base '{base_id}' is not registered "
                    "in the base ledger and carries no base_snapshot",
                    details={"base_id": base_id, "line_id": line_id},
                )
            total_bags += bags
            total_tonnes += line_tonnes

            line: dict[str, Any] = {
                "line_id": line_id,
                "rank_position": rank,
                "base_id": base.base_id,
                "base_name": base.base_name,
                "zone_code": base.zone_code,
                "variety": base.variety,
                "generation": base.generation,
                "allocated_bags": bags,
                "allocated_tonnes": str(line_tonnes),
                "fused_score": raw_line.get("fused_score"),
                "calibrated_prob": str(raw_line["calibrated_prob"]) if raw_line.get("calibrated_prob") is not None else None,
                "base_snapshot": base.to_dict(),
            }
            lines.append(line)

        lines.sort(key=lambda item: item["rank_position"])
        total_tonnes = total_tonnes.quantize(_TONNES_QUANTUM)

        created_raw = str(raw.get("created_at_utc", "")).strip()
        created_at = (
            utc_parse_iso(created_raw).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            if created_raw
            else utc_now_iso()
        )

        manifest: dict[str, Any] = {
            "order_id": order_id,
            "order_type": str(raw.get("order_type", "SEED_POTATO_DISTRIBUTION_ORDER")),
            "cooperative_id": cooperative_id,
            "cooperative_name": str(raw.get("cooperative_name", "")),
            "source_request_id": str(raw.get("source_request_id", "")).strip() or None,
            "warehouse_id": str(raw.get("warehouse_id", "")).strip() or None,
            "warehouse_name": str(raw.get("warehouse_name", "")),
            "order_status": str(
                raw.get("order_status", OrderLifecycleStatus.BAGGED_PENDING_SHIPMENT.value)
            ).strip(),
            "bag_state": str(raw.get("bag_state", "BAGGED")).strip(),
            "bag_state_label": str(
                raw.get("bag_state_label", "已拆袋分装就位、待发运")
            ),
            "reconciliation_mode": mode,
            "check_at_utc": check_at_norm,
            "planned_ship_at_utc": planned_norm,
            "destination_region": destination,
            "created_at_utc": created_at,
            "note": str(raw.get("note", "")),
            "line_count": len(lines),
            "total_bags": total_bags,
            "total_tonnes": str(total_tonnes),
            "lines": lines,
        }
        return manifest

    def _base_for_line(self, line: dict[str, Any]) -> SeedTuberBaseRecord:
        base = self.bases_by_id.get(line["base_id"])
        if base is not None:
            return base
        snapshot = line.get("base_snapshot")
        if isinstance(snapshot, dict):
            return SeedTuberBaseRecord.from_dict(snapshot)
        raise ValidationError(
            "ERR_ORDER_LINE_BASE_UNKNOWN",
            f"Base '{line['base_id']}' is not registered in the base ledger and has no snapshot",
            details={"base_id": line["base_id"], "line_id": line["line_id"]},
        )

    # ------------------------------------------------------------------
    # Adjudication
    # ------------------------------------------------------------------

    def _active_snapshot(self, snapshot: QuarantineSnapshot | None) -> QuarantineSnapshot:
        if snapshot is not None:
            return snapshot
        if self.vault is None:
            raise ValidationError(
                "ERR_DISPATCH_VAULT_NOT_CONFIGURED",
                "An active quarantine snapshot or vault service is required for dispatch adjudication",
            )
        return self.vault.get_active_snapshot()

    def _load_order_manifest(self, order_id: str) -> dict[str, Any]:
        row = self.store.get_dispatch_order(order_id)
        if row is None:
            raise SeedPotatoError(
                "ERR_ORDER_NOT_FOUND",
                f"Dispatch order '{order_id}' not found in the dispatch ledger",
                http_status=404,
                details={"order_id": order_id},
            )
        return row["manifest"]

    def _build_line_decisions(
        self,
        manifest: dict[str, Any],
        snapshot: QuarantineSnapshot,
        reviews: list[dict[str, Any]],
        prior_conclusion_payloads: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Evaluate every immutable line against the active snapshot and review history."""
        prior_hold_basis_by_line: dict[str, dict[str, Any]] = {}
        for payload in prior_conclusion_payloads:  # oldest first -> latest wins
            for decision in payload.get("line_decisions", []):
                if decision.get("line_state") == LineState.HELD_BAN.value and decision.get("hold_basis"):
                    prior_hold_basis_by_line[decision["line_id"]] = decision["hold_basis"]

        review_by_line: dict[str, dict[str, Any]] = {}
        for review in reviews:  # oldest first -> latest valid review wins
            if str(review.get("config_hash")) != snapshot.config_hash:
                continue
            if int(review.get("snapshot_version", -1)) != snapshot.version:
                continue
            for line_id in review.get("line_ids", []):
                review_by_line[str(line_id)] = review

        rules_by_id = {rule.rule_id: rule for rule in snapshot.rules}
        decisions: list[dict[str, Any]] = []

        for line in sorted(manifest["lines"], key=lambda item: item["rank_position"]):
            base = self._base_for_line(line)
            verdict = arbitrate_base_against_rules(
                base,
                destination_region=manifest["destination_region"],
                requested_at_utc=manifest["check_at_utc"],
                rules=snapshot.rules,
                config_hash=snapshot.config_hash,
                # An order line is a lot sourced from a specific base/origin zone;
                # zone embargoes adjudicate the origin, not the buyer destination.
                match_destination=False,
            )
            ticket = (
                None
                if verdict.allowed
                else build_intercept_ticket(
                    request_id=manifest.get("source_request_id") or manifest["order_id"],
                    base=base,
                    destination_region=manifest["destination_region"],
                    evaluated_at_utc=manifest["check_at_utc"],
                    verdict=verdict,
                )
            )

            current_basis: dict[str, Any] | None = None
            if not verdict.allowed:
                winning_rule = rules_by_id.get(verdict.winning_rule_id)
                current_basis = {
                    "winning_rule_id": verdict.winning_rule_id,
                    "category": verdict.category,
                    "priority": verdict.priority,
                    "reason_code": verdict.reason_code,
                    "matched_rule_ids": list(verdict.matched_rule_ids),
                    "shadowed_rule_ids": list(verdict.shadowed_rule_ids),
                    "effective_from": winning_rule.effective_from if winning_rule else None,
                    "effective_to": winning_rule.effective_to if winning_rule else None,
                    "rule_notes": winning_rule.notes if winning_rule else "",
                    "config_hash": snapshot.config_hash,
                    "snapshot_version": snapshot.version,
                    "evaluated_at_utc": manifest["check_at_utc"],
                }

            prior_basis = prior_hold_basis_by_line.get(line["line_id"])
            review = review_by_line.get(line["line_id"])
            review_ref = self._review_ref(review) if review is not None else None

            if not verdict.allowed:
                # Active hard ban always dominates; a review can never override it.
                state = LineState.HELD_BAN.value
                effective_basis = current_basis
                review_ref = None
            elif review is not None and review.get("decision") == "APPROVE":
                state = LineState.REVIEW_RELEASED.value
                effective_basis = prior_basis
            elif review is not None and review.get("decision") == "REJECT":
                state = LineState.HELD_REVIEW_REJECTED.value
                effective_basis = prior_basis
            elif prior_basis is not None:
                # Ban cleared by a new rule version/rollback, but review gate not passed.
                state = LineState.HELD_PENDING_REVIEW.value
                effective_basis = prior_basis
            else:
                state = LineState.SHIP_READY.value
                effective_basis = None

            decisions.append(
                {
                    "line_id": line["line_id"],
                    "rank_position": line["rank_position"],
                    "base_id": line["base_id"],
                    "base_name": line.get("base_name") or base.base_name,
                    "zone_code": line.get("zone_code") or base.zone_code,
                    "variety": line.get("variety") or base.variety,
                    "generation": line.get("generation") or base.generation,
                    "allocated_bags": line["allocated_bags"],
                    "allocated_tonnes": line["allocated_tonnes"],
                    "fused_score": line.get("fused_score"),
                    "calibrated_prob": line.get("calibrated_prob"),
                    "line_state": state,
                    "dispatchable": state in {
                        LineState.SHIP_READY.value,
                        LineState.REVIEW_RELEASED.value,
                    },
                    "verdict": verdict.to_dict(),
                    "intercept_ticket": ticket.to_dict() if ticket is not None else None,
                    "hold_basis": effective_basis,
                    "prior_hold_basis": prior_basis,
                    "review": review_ref,
                }
            )
        return decisions

    @staticmethod
    def _review_ref(review: dict[str, Any]) -> dict[str, Any]:
        return {
            "review_id": review["review_id"],
            "reviewer": review["reviewer"],
            "decision": review["decision"],
            "note": review.get("note", ""),
            "created_at_utc": review["created_at_utc"],
            "config_hash": review["config_hash"],
            "snapshot_version": review["snapshot_version"],
        }

    def _build_conclusion(
        self,
        manifest: dict[str, Any],
        snapshot: QuarantineSnapshot,
        reviews: list[dict[str, Any]],
        prior_payloads: list[dict[str, Any]],
        *,
        sequence: int,
        created_at_utc: str,
    ) -> dict[str, Any]:
        line_decisions = self._build_line_decisions(manifest, snapshot, reviews, prior_payloads)
        kind, scope, rationale = adjudicate_scope(manifest, line_decisions)
        reconciliation = build_reconciliation(manifest, line_decisions)
        fingerprint = compute_state_fingerprint(
            order_id=manifest["order_id"],
            config_hash=snapshot.config_hash,
            snapshot_version=snapshot.version,
            line_decisions=line_decisions,
            review_ids=[review["review_id"] for review in reviews],
        )
        conclusion_id = "DC-" + sha12(manifest["order_id"] + ":" + fingerprint)
        payload = {
            "conclusion_id": conclusion_id,
            "sequence": sequence,
            "order_id": manifest["order_id"],
            "kind": kind,
            "scope": scope,
            "state_fingerprint": fingerprint,
            "config_hash": snapshot.config_hash,
            "snapshot_version": snapshot.version,
            "created_at_utc": created_at_utc,
            "evaluated_at_utc": manifest["check_at_utc"],
            "line_decisions": line_decisions,
            "scope_rationale": rationale,
            "reconciliation": reconciliation,
        }
        payload["headline"] = build_headline(manifest, payload)
        return payload

    def adjudicate_order(
        self,
        order_id: str,
        *,
        snapshot: QuarantineSnapshot | None = None,
    ) -> dict[str, Any]:
        """Adjudicate an order against the active rules; idempotent for unchanged state."""
        manifest = self._load_order_manifest(order_id)
        active = self._active_snapshot(snapshot)
        reviews = self.store.list_dispatch_reviews(order_id)
        history = self.store.list_dispatch_conclusions(order_id)
        prior_payloads = [row["payload"] for row in history]

        candidate = self._build_conclusion(
            manifest,
            active,
            reviews,
            prior_payloads,
            sequence=len(history) + 1,
            created_at_utc=utc_now_iso(),
        )

        effective = self.store.get_effective_dispatch_conclusion(order_id)
        if effective is not None and effective["conclusion_id"] == candidate["conclusion_id"]:
            replay = dict(effective["payload"])
            replay["idempotent_replay"] = True
            return replay

        inserted = self.store.insert_dispatch_conclusion(
            {
                "conclusion_id": candidate["conclusion_id"],
                "order_id": order_id,
                "config_hash": candidate["config_hash"],
                "snapshot_version": candidate["snapshot_version"],
                "kind": candidate["kind"],
                "scope": candidate["scope"],
                "state_fingerprint": candidate["state_fingerprint"],
                "idempotency_key": None,
                "payload": candidate,
                "created_at_utc": candidate["created_at_utc"],
            }
        )
        if not inserted:
            # A concurrent identical retry committed the same deterministic conclusion first.
            winner = self.store.get_effective_dispatch_conclusion(order_id)
            replay = dict(winner["payload"]) if winner is not None else dict(candidate)
            replay["idempotent_replay"] = True
            return replay

        result = dict(candidate)
        result["idempotent_replay"] = False
        return result

    def refresh_all(self) -> list[dict[str, Any]]:
        """Re-adjudicate every registered order after a rule publish/rollback."""
        return [
            self.adjudicate_order(order_row["order_id"])
            for order_row in self.store.list_dispatch_orders()
        ]

    # ------------------------------------------------------------------
    # Review (复核) gate
    # ------------------------------------------------------------------

    def submit_review(
        self,
        order_id: str,
        *,
        reviewer: str,
        decision: str,
        note: str = "",
        line_ids: list[str] | tuple[str, ...] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit an APPROVE/REJECT review; retries with the same key are idempotent."""
        reviewer = str(reviewer or "").strip()
        decision = str(decision or "").strip().upper()
        if not reviewer:
            raise ValidationError("ERR_REVIEW_REVIEWER_REQUIRED", "Review requires a non-empty reviewer identity")
        if decision not in REVIEW_DECISIONS:
            raise ValidationError(
                "ERR_REVIEW_INVALID_DECISION",
                f"Review decision must be one of {REVIEW_DECISIONS}",
                details={"received": decision},
            )

        manifest = self._load_order_manifest(order_id)
        active = self._active_snapshot(None)
        reviews = self.store.list_dispatch_reviews(order_id)
        history = self.store.list_dispatch_conclusions(order_id)
        prior_payloads = [row["payload"] for row in history]

        target_line_ids = tuple(sorted(str(lid) for lid in (line_ids or ())))
        if idempotency_key:
            dedup_key = f"idem:{str(idempotency_key).strip()}"
        else:
            dedup_key = (
                f"fp:{order_id}|v{active.version}|{active.config_hash}|"
                f"{reviewer}|{decision}|{canonical_json(note)}|{','.join(target_line_ids)}"
            )

        existing = self.store.get_dispatch_review_by_dedup(dedup_key)
        if existing is not None:
            conclusion = self.adjudicate_order(order_id)
            return {"review": existing, "conclusion": conclusion, "replayed": True}

        # Build the current state WITHOUT the new review to validate the approval gate.
        current_decisions = self._build_line_decisions(manifest, active, reviews, prior_payloads)
        known_ids = {line["line_id"] for line in current_decisions}
        if target_line_ids:
            unknown = [lid for lid in target_line_ids if lid not in known_ids]
            if unknown:
                raise ValidationError(
                    "ERR_REVIEW_LINE_UNKNOWN",
                    f"Review references unknown line ids: {unknown}",
                    details={"unknown_line_ids": unknown},
                )
            targets = [line for line in current_decisions if line["line_id"] in set(target_line_ids)]
        else:
            targets = [
                line
                for line in current_decisions
                if line["line_state"] in NON_DISPATCHABLE_STATES
            ]

        if decision == "APPROVE":
            active_ban = [line for line in targets if line["line_state"] == LineState.HELD_BAN.value]
            if active_ban:
                raise SeedPotatoError(
                    "ERR_REVIEW_BAN_ACTIVE",
                    "复核通过被系统拒绝：当前生效禁运仍命中待复核配货行，硬禁运不得由人工复核解除",
                    http_status=409,
                    details={
                        "order_id": order_id,
                        "active_version": active.version,
                        "config_hash": active.config_hash,
                        "active_ban_lines": [
                            {
                                "line_id": line["line_id"],
                                "base_id": line["base_id"],
                                "winning_rule_id": (line.get("hold_basis") or {}).get("winning_rule_id"),
                                "reason_code": (line.get("hold_basis") or {}).get("reason_code"),
                            }
                            for line in active_ban
                        ],
                    },
                )

        review_id = f"REV-{sha12(f'review:{dedup_key}')}"
        record = {
            "review_id": review_id,
            "order_id": order_id,
            "reviewer": reviewer,
            "decision": decision,
            "note": str(note or ""),
            "line_ids": [line["line_id"] for line in targets] if not target_line_ids else list(target_line_ids),
            "config_hash": active.config_hash,
            "snapshot_version": active.version,
            "dedup_key": dedup_key,
            "created_at_utc": utc_now_iso(),
        }
        inserted = self.store.insert_dispatch_review(
            {
                "review_id": review_id,
                "order_id": order_id,
                "reviewer": reviewer,
                "decision": decision,
                "config_hash": active.config_hash,
                "snapshot_version": active.version,
                "dedup_key": dedup_key,
                "payload": record,
                "created_at_utc": record["created_at_utc"],
            }
        )
        if not inserted:
            # Concurrent retry lost the unique-dedup race: return the original review.
            winner = self.store.get_dispatch_review_by_dedup(dedup_key)
            conclusion = self.adjudicate_order(order_id)
            return {"review": winner, "conclusion": conclusion, "replayed": True}

        conclusion = self.adjudicate_order(order_id)
        return {"review": record, "conclusion": conclusion, "replayed": False}

    # ------------------------------------------------------------------
    # Ledger queries
    # ------------------------------------------------------------------

    def get_order_status(self, order_id: str, *, refresh: bool = True) -> dict[str, Any]:
        """Return the order view with its effective conclusion and version consistency."""
        manifest = self._load_order_manifest(order_id)
        conclusion: dict[str, Any] | None
        if refresh:
            conclusion = self.adjudicate_order(order_id)
        else:
            effective_row = self.store.get_effective_dispatch_conclusion(order_id)
            conclusion = effective_row["payload"] if effective_row else None

        effective_row = self.store.get_effective_dispatch_conclusion(order_id)
        history_rows = self.store.list_dispatch_conclusions(order_id)
        reviews = self.store.list_dispatch_reviews(order_id)
        active = self.vault.get_active_snapshot() if self.vault is not None else None

        version_consistent = bool(
            effective_row is not None
            and active is not None
            and effective_row["config_hash"] == active.config_hash
            and effective_row["snapshot_version"] == active.version
        )
        history = [
            {
                "conclusion_id": row["conclusion_id"],
                "kind": row["kind"],
                "scope": row["scope"],
                "snapshot_version": row["snapshot_version"],
                "config_hash": row["config_hash"],
                "is_effective": row["is_effective"],
                "created_at_utc": row["created_at_utc"],
                "sequence": row["payload"].get("sequence"),
            }
            for row in history_rows
        ]
        headline = (conclusion or {}).get("headline", "")
        view = OrderStatusView(
            order=manifest,
            active_snapshot=(
                {"version": active.version, "config_hash": active.config_hash} if active else None
            ),
            effective_conclusion=conclusion,
            version_consistent=version_consistent,
            conclusion_history=tuple(history),
            reviews=tuple(reviews),
            headline=headline,
        )
        return view.to_dict()

    def list_orders(self) -> dict[str, Any]:
        """List orders with their current effective conclusion kind/scope."""
        orders: list[dict[str, Any]] = []
        for row in self.store.list_dispatch_orders():
            effective = self.store.get_effective_dispatch_conclusion(row["order_id"])
            orders.append(
                {
                    **row,
                    "effective_conclusion_id": effective["conclusion_id"] if effective else None,
                    "effective_kind": effective["kind"] if effective else None,
                    "effective_scope": effective["scope"] if effective else None,
                    "effective_config_hash": effective["config_hash"] if effective else None,
                }
            )
        return {"order_count": len(orders), "orders": orders}
