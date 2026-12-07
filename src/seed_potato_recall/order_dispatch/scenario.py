"""End-to-end narrative scenario: bagged order -> new blight publish -> scope ruling -> rollback -> review -> idempotent retries.

The runner is data-driven by ``sample_data/dispatch_scenario.json`` and reuses the
real multi-channel recall pipeline to materialize the order's original line
manifest (ranks + bags + tonnage), so every number in the ledger traces back to
the seeded bases and calibration/quota engines.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from seed_potato_recall.core import SeedPotatoError, atomic_write_json, utc_now_iso
from seed_potato_recall.cli import SeedPotatoRuntime

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SCENARIO_PATH = PROJECT_ROOT / "sample_data" / "dispatch_scenario.json"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "data" / "dispatch_scenario_report.json"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _line_id(order_id: str, rank: int) -> str:
    return f"{order_id}-L{rank:02d}"


def run_dispatch_scenario(
    runtime: SeedPotatoRuntime,
    *,
    scenario_path: str | Path | None = None,
    report_path: str | Path | None = DEFAULT_REPORT_PATH,
) -> dict[str, Any]:
    """Execute the full dispatch saga and return a structured, assertable report."""
    scenario_file = Path(scenario_path) if scenario_path is not None else DEFAULT_SCENARIO_PATH
    scenario = _load_json(scenario_file)
    order_meta = scenario["order"]
    order_id = order_meta["order_id"]
    paths = scenario["project_paths"]

    # ------------------------------------------------------------------
    # Stage 0: materialize the bagged order from the real recall ledger (v1).
    # ------------------------------------------------------------------
    requests_doc = _load_json(PROJECT_ROOT / paths["source_requests"])
    source_req_id = paths["source_request_id"]
    req_payload = next(
        item for item in requests_doc["normal_requests"] if item["request_id"] == source_req_id
    )
    run_v1 = runtime.execute_recall(req_payload)

    rank_by_base = {c["base_id"]: int(c["calibrated_rank"]) for c in run_v1["calibration"]["candidates"]}
    fused_by_base = {c["base_id"]: c["fused_score"] for c in run_v1["calibration"]["candidates"]}
    prob_by_base = {c["base_id"]: c["calibrated_prob"] for c in run_v1["calibration"]["candidates"]}

    lines: list[dict[str, Any]] = []
    for allocation in run_v1["quota_plan"]["allocations"]:
        base_id = allocation["base_id"]
        rank = rank_by_base[base_id]
        lines.append(
            {
                "line_id": _line_id(order_id, rank),
                "rank_position": rank,
                "base_id": base_id,
                "allocated_bags": int(allocation["allocated_bags"]),
                "allocated_tonnes": allocation["allocated_tonnes"],
                "fused_score": fused_by_base.get(base_id),
                "calibrated_prob": prob_by_base.get(base_id),
            }
        )
    order_payload = {**order_meta, "lines": lines}
    order_manifest = runtime.dispatch.register_order(order_payload)

    c1 = runtime.dispatch.adjudicate_order(order_id)
    h1 = runtime.vault.get_active_snapshot().config_hash
    v1_version = runtime.vault.get_active_snapshot().version

    # ------------------------------------------------------------------
    # Stage 1: concurrent publish of the new-version late-blight package.
    # ------------------------------------------------------------------
    baseline_doc = _load_json(PROJECT_ROOT / paths["baseline_rules"])
    ledger_doc = _load_json(PROJECT_ROOT / paths["phytosanitary_ledger"])
    v2_rules = (
        list(baseline_doc["rules"])
        + list(ledger_doc["publish_update_scenario"]["new_rules"])
        + list(scenario["new_blight_rules"])
    )
    race_cfg = scenario["publish_race"]
    actors = list(race_cfg["actors"])

    def _publish(actor: str) -> dict[str, Any]:
        try:
            result = runtime.vault.publish_rules(
                v2_rules,
                expected_version=int(race_cfg["expected_version"]),
                actor=actor,
                reason=race_cfg["reason"],
            )
            return {
                "actor": actor,
                "outcome": "COMMITTED",
                "version": result.version,
                "previous_version": result.previous_version,
                "config_hash": result.config_hash,
            }
        except SeedPotatoError as exc:
            return {
                "actor": actor,
                "outcome": "REJECTED",
                "error_code": exc.code,
                "http_status": exc.http_status,
                "message": exc.message,
                "details": exc.details,
            }

    with ThreadPoolExecutor(max_workers=len(actors)) as pool:
        publish_attempts = list(pool.map(_publish, actors))
    winners = [attempt for attempt in publish_attempts if attempt["outcome"] == "COMMITTED"]
    losers = [attempt for attempt in publish_attempts if attempt["outcome"] == "REJECTED"]
    pub = winners[0] if winners else None
    h2 = pub["config_hash"] if pub else None
    v2_version = pub["version"] if pub else None

    c2 = runtime.dispatch.adjudicate_order(order_id)

    # ------------------------------------------------------------------
    # Stage 2: rollback to v1; stopped lines require review to recover.
    # ------------------------------------------------------------------
    rb_cfg = scenario["rollback"]
    rollback = runtime.vault.rollback_rules(
        target_version=int(rb_cfg["target_version"]),
        expected_version=int(v2_version or 0),
        actor=rb_cfg["actor"],
        reason=rb_cfg["reason"],
    )
    h3 = rollback.config_hash
    v3_version = rollback.version
    c3 = runtime.dispatch.adjudicate_order(order_id)

    # ------------------------------------------------------------------
    # Stage 3: idempotent review storm (concurrent retries + sequential retries).
    # ------------------------------------------------------------------
    review_cfg = scenario["review"]
    review_key = review_cfg["idempotency_key"]

    def _review_call(tag: str) -> dict[str, Any]:
        result = runtime.dispatch.submit_review(
            order_id,
            reviewer=review_cfg["reviewer"],
            decision=review_cfg["decision"],
            note=review_cfg["note"],
            idempotency_key=review_key,
        )
        return {
            "call": tag,
            "replayed": bool(result["replayed"]),
            "review_id": result["review"]["review_id"],
            "conclusion_id": result["conclusion"]["conclusion_id"],
            "conclusion_kind": result["conclusion"]["kind"],
        }

    concurrent_n = int(review_cfg["concurrent_retries"])
    with ThreadPoolExecutor(max_workers=concurrent_n) as pool:
        storm_calls = list(pool.map(lambda i: _review_call(f"concurrent-{i + 1:02d}"), range(concurrent_n)))
    sequential_calls = [
        _review_call(f"sequential-{i + 1:02d}") for i in range(int(review_cfg["sequential_retries"]))
    ]
    review_calls = storm_calls + sequential_calls
    replay_false_calls = [call for call in review_calls if not call["replayed"]]
    review_rows = runtime.store.list_dispatch_reviews(order_id)
    conclusion_rows = runtime.store.list_dispatch_conclusions(order_id)

    final_view = runtime.dispatch.get_order_status(order_id, refresh=True)
    active_now = runtime.vault.get_active_snapshot()

    # ------------------------------------------------------------------
    # Invariant checks (also asserted by tests).
    # ------------------------------------------------------------------
    line_by_id = {line["line_id"]: line for line in c2["line_decisions"]}
    held_c2 = [line for line in c2["line_decisions"] if line["line_state"] == "HELD_BAN"]
    l3_id = _line_id(order_id, 3)
    l1_id = _line_id(order_id, 1)
    l2_id = _line_id(order_id, 2)
    c3_l3 = next(line for line in c3["line_decisions"] if line["line_id"] == l3_id)
    c4 = final_view["effective_conclusion"]
    c4_l3 = next(line for line in c4["line_decisions"] if line["line_id"] == l3_id)
    ship_group_c2 = next(g for g in c2["reconciliation"]["dispatch_groups"] if g["group_type"] == "SHIP_NOW_SPLIT")
    hold_group_c2 = next(g for g in c2["reconciliation"]["dispatch_groups"] if g["group_type"] == "HOLD_QUARANTINE_BAN")

    checks: list[dict[str, Any]] = [
        {
            "name": "order_manifest_traces_to_recall_ledger",
            "passed": (
                order_manifest["line_count"] == len(lines) == 7
                and order_manifest["total_bags"] == run_v1["total_allocated_bags"] == 300
                and order_manifest["total_tonnes"] == str(run_v1["total_allocated_tonnes"]) == "15.000"
                and bool(run_v1["run_id"])
            ),
            "detail": {"source_run_id": run_v1["run_id"], "lines": len(lines), "bags": 300},
        },
        {
            "name": "v1_baseline_all_clear_ready_to_ship",
            "passed": c1["kind"] == "READY_TO_SHIP" and c1["scope"] == "NONE" and c1["snapshot_version"] == v1_version,
            "detail": {"conclusion_id": c1["conclusion_id"], "kind": c1["kind"], "hash": h1},
        },
        {
            "name": "concurrent_publish_single_committer_with_stale_reject",
            "passed": (
                len(winners) == 1
                and winners[0]["version"] == 2
                and len(losers) == 1
                and losers[0]["error_code"] == "ERR_STALE_VERSION"
            ),
            "detail": {"attempts": publish_attempts},
        },
        {
            "name": "new_blight_hits_line3_and_immediately_holds",
            "passed": (
                c2["kind"] == "PARTIAL_HOLD"
                and c2["scope"] == "LINE_PARTIAL"
                and [line["line_id"] for line in held_c2] == [l3_id]
                and held_c2[0]["hold_basis"]["winning_rule_id"] == "RULE-BLIGHT-DX-2026"
                and held_c2[0]["hold_basis"]["category"] == "late_blight_ban"
                and held_c2[0]["hold_basis"]["priority"] == 400
                and held_c2[0]["hold_basis"]["reason_code"] == "ERR_LATE_BLIGHT_ACTIVE_ZONE"
                and held_c2[0]["intercept_ticket"] is not None
                and c2["config_hash"] == h2
                and c2["snapshot_version"] == v2_version
            ),
            "detail": {
                "held_lines": [
                    {
                        "line_id": line["line_id"],
                        "base_id": line["base_id"],
                        "bags": line["allocated_bags"],
                        "basis": line["hold_basis"],
                        "ticket_id": line["intercept_ticket"]["ticket_id"],
                    }
                    for line in held_c2
                ]
            },
        },
        {
            "name": "line_partial_scope_protects_ahead_compliant_ranks_and_reconciles",
            "passed": (
                line_by_id[l1_id]["line_state"] == "SHIP_READY"
                and line_by_id[l2_id]["line_state"] == "SHIP_READY"
                and int(line_by_id[l1_id]["allocated_bags"]) == 144
                and int(line_by_id[l2_id]["allocated_bags"]) == 86
                and ship_group_c2["total_bags"] == 253
                and hold_group_c2["total_bags"] == 47
                and c2["reconciliation"]["conservation_verified"] is True
            ),
            "detail": {
                "ahead_lines": [
                    {"line_id": l1_id, "base_id": line_by_id[l1_id]["base_id"], "bags": 144, "state": "SHIP_READY"},
                    {"line_id": l2_id, "base_id": line_by_id[l2_id]["base_id"], "bags": 86, "state": "SHIP_READY"},
                ],
                "ship_group": {"id": ship_group_c2["group_id"], "bags": ship_group_c2["total_bags"], "line_ids": ship_group_c2["line_ids"]},
                "hold_group": {"id": hold_group_c2["group_id"], "bags": hold_group_c2["total_bags"], "line_ids": hold_group_c2["line_ids"]},
            },
        },
        {
            "name": "rollback_clears_ban_but_review_gate_keeps_line_held",
            "passed": (
                rollback.version == 3
                and h3 == h1
                and c3["kind"] == "REVIEW_PENDING"
                and c3["scope"] == "LINE_PARTIAL"
                and c3_l3["line_state"] == "HELD_PENDING_REVIEW"
                and c3_l3["hold_basis"]["winning_rule_id"] == "RULE-BLIGHT-DX-2026"
                and c3["config_hash"] == h3
            ),
            "detail": {"rollback_version": rollback.version, "hash_matches_v1": h3 == h1, "l3_state": c3_l3["line_state"]},
        },
        {
            "name": "review_retry_idempotent_single_review_single_new_conclusion",
            "passed": (
                len(review_rows) == 1
                and len(replay_false_calls) == 1
                and len({call["conclusion_id"] for call in review_calls}) == 1
                and all(call["conclusion_id"] == c4["conclusion_id"] for call in review_calls)
                and len(conclusion_rows) == 4
                and [row["kind"] for row in conclusion_rows]
                == ["READY_TO_SHIP", "PARTIAL_HOLD", "REVIEW_PENDING", "RELEASED_AFTER_REVIEW"]
                and c4_l3["line_state"] == "REVIEW_RELEASED"
                and c4["kind"] == "RELEASED_AFTER_REVIEW"
            ),
            "detail": {
                "review_count": len(review_rows),
                "replay_false_calls": replay_false_calls,
                "review_call_count": len(review_calls),
                "conclusion_ids": [row["conclusion_id"] for row in conclusion_rows],
                "review_calls": review_calls,
            },
        },
        {
            "name": "effective_ledger_conclusion_matches_active_version",
            "passed": (
                final_view["version_consistent"] is True
                and c4["config_hash"] == active_now.config_hash == h3
                and c4["snapshot_version"] == active_now.version == v3_version == 3
                and final_view["effective_conclusion"]["conclusion_id"] == c4["conclusion_id"]
            ),
            "detail": {
                "active_version": active_now.version,
                "active_hash": active_now.config_hash,
                "effective_conclusion_id": c4["conclusion_id"],
            },
        },
    ]

    report: dict[str, Any] = {
        "scenario_id": scenario["scenario_id"],
        "generated_at_utc": utc_now_iso(),
        "db_path": str(runtime.db_path),
        "target_order_id": order_id,
        "active_version": active_now.version,
        "active_config_hash": active_now.config_hash,
        "headline_embargo_moment": c2["headline"],
        "headline_final_after_review": c4["headline"],
        "stages": {
            "stage_0_register_from_recall_v1": {
                "source_run_id": run_v1["run_id"],
                "source_config_hash": h1,
                "conclusion": c1,
            },
            "stage_1_concurrent_publish_v2": {
                "publish_attempts": publish_attempts,
                "committed": pub,
                "conclusion_under_v2": c2,
            },
            "stage_2_rollback_to_v1": {
                "rollback": rollback.to_dict(),
                "conclusion_after_rollback": c3,
            },
            "stage_3_review_idempotency_storm": {
                "review_record": review_rows[0] if review_rows else None,
                "calls": review_calls,
                "conclusion_history": [
                    {
                        "conclusion_id": row["conclusion_id"],
                        "kind": row["kind"],
                        "scope": row["scope"],
                        "snapshot_version": row["snapshot_version"],
                        "config_hash": row["config_hash"],
                        "created_at_utc": row["created_at_utc"],
                    }
                    for row in conclusion_rows
                ],
                "final_status_view": final_view,
            },
        },
        "checks": checks,
        "all_invariants_verified": all(check["passed"] for check in checks),
    }

    if report_path is not None:
        receipt = atomic_write_json(Path(report_path), report)
        report["export_receipt"] = receipt
    return report
