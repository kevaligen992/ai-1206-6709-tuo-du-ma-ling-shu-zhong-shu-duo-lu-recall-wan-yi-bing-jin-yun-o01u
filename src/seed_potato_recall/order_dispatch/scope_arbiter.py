"""Deterministic stop-scope adjudication, reconciliation manifest, and ledger narrative.

The arbiter resolves the operational trade-off described by the scenario:

* Whole-order stoppage would freeze compliant bases that were ranked ahead of the
  epidemic-hit allocation;
* Stopping only the hit line can break warehouse reconciliation against the
  original order unless the original line manifest is preserved and every
  dispatch/hold group references the original order.

The system therefore defaults to ``LINE_PARTIAL`` scope with a conserved
reconciliation manifest (every original line kept, grouped into ship/hold
groups that reference the original order). ``WHOLE_ORDER`` is only chosen
when every line is blocked or the order is declared sealed/non-splittable.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Any

from seed_potato_recall.core import canonical_json
from seed_potato_recall.order_dispatch.contracts import (
    ConclusionKind,
    LineState,
    NON_DISPATCHABLE_STATES,
    ReconciliationMode,
    StopScope,
)

TONNES_QUANTUM = Decimal("0.001")


def sha12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12].upper()


def line_ref(line: dict[str, Any]) -> str:
    """Compact human-readable line reference used in rationale strings."""
    return (
        f"{line['line_id']}({line['base_id']},"
        f"rank{line['rank_position']},{line['allocated_bags']}袋)"
    )


def compute_state_fingerprint(
    *,
    order_id: str,
    config_hash: str,
    snapshot_version: int,
    line_decisions: list[dict[str, Any]],
    review_ids: list[str],
) -> str:
    """Stable fingerprint of everything that determines the shipping conclusion."""
    state_material = [
        {
            "line_id": line["line_id"],
            "rank": line["rank_position"],
            "state": line["line_state"],
            "winning_rule_id": (line.get("hold_basis") or {}).get("winning_rule_id"),
            "review_id": (line.get("review") or {}).get("review_id"),
        }
        for line in sorted(line_decisions, key=lambda item: item["rank_position"])
    ]
    material = {
        "order_id": order_id,
        "config_hash": config_hash,
        "snapshot_version": snapshot_version,
        "line_states": state_material,
        "review_ids": sorted(review_ids),
    }
    return hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()


def adjudicate_scope(
    order: dict[str, Any],
    line_decisions: list[dict[str, Any]],
) -> tuple[str, str, list[str]]:
    """Return ``(conclusion_kind, stop_scope, rationale_lines)`` for an order."""
    total = len(line_decisions)
    held = [line for line in line_decisions if line["line_state"] in NON_DISPATCHABLE_STATES]
    ban_held = [line for line in line_decisions if line["line_state"] == LineState.HELD_BAN.value]
    review_pending = [
        line
        for line in line_decisions
        if line["line_state"]
        in {LineState.HELD_PENDING_REVIEW.value, LineState.HELD_REVIEW_REJECTED.value}
    ]
    review_released = [
        line for line in line_decisions if line["line_state"] == LineState.REVIEW_RELEASED.value
    ]
    rationale: list[str] = []

    if not held:
        if review_released:
            kind = ConclusionKind.RELEASED_AFTER_REVIEW.value
            rationale.append(
                f"全部 {total} 个配货行均可发运，其中 {len(review_released)} 行已经复核通过恢复"
            )
        else:
            kind = ConclusionKind.READY_TO_SHIP.value
            rationale.append(f"全部 {total} 个配货行均通过当前生效检疫规则裁决，无停发命中")
        return kind, StopScope.NONE.value, rationale

    earliest_held_rank = min(line["rank_position"] for line in held)
    ahead_compliant = [
        line
        for line in line_decisions
        if line["rank_position"] < earliest_held_rank
        and line["line_state"] not in NON_DISPATCHABLE_STATES
    ]
    ahead_bags = sum(int(line["allocated_bags"]) for line in ahead_compliant)

    sealed = order.get("reconciliation_mode") == ReconciliationMode.ORDER_SEALED.value
    if sealed or len(held) == total:
        scope = StopScope.WHOLE_ORDER.value
        kind = ConclusionKind.FULL_HOLD.value if ban_held else ConclusionKind.REVIEW_PENDING.value
        if sealed:
            rationale.append("配货单对账模式为 ORDER_SEALED（整单封签不可拆分），系统裁定整单停发")
        else:
            rationale.append(f"全部 {total} 个配货行均不可发运，系统裁定整单停发")
        if ahead_compliant:
            refs = ", ".join(line_ref(line) for line in ahead_compliant)
            rationale.append(
                f"注意：排名更靠前的合规行 [{refs}] 共 {ahead_bags} 袋被整单范围一并冻结，"
                "需在解封后优先恢复"
            )
        return kind, scope, rationale

    scope = StopScope.LINE_PARTIAL.value
    kind = ConclusionKind.PARTIAL_HOLD.value if ban_held else ConclusionKind.REVIEW_PENDING.value
    rationale.append(
        f"系统裁定停发范围=行级部分停发（LINE_PARTIAL）：{len(held)}/{total} 行不可发，"
        f"其余 {total - len(held)} 行合规可发；不做整单停发"
    )
    if ahead_compliant:
        refs = ", ".join(line_ref(line) for line in ahead_compliant)
        rationale.append(
            f"原召回排名排在停发行之前的合规基地行 [{refs}] 共 {ahead_bags} 袋保持发运资格，"
            "未被涉疫行连累"
        )
    rationale.append(
        "原配货单全部行清单（含排名/袋数/吨位）原样保留，按行生成勾稽分组，"
        "仓库可凭分组引用原单号逐行对账，无需删行或重开原单"
    )
    if review_pending and not ban_held:
        rationale.append(
            "禁运规则版本已变更/回滚，涉疫行当前不再命中规则，但按规程须经复核通过后方可恢复"
        )
    return kind, scope, rationale


def _group(
    *,
    group_id: str,
    group_type: str,
    order_id: str,
    lines: list[dict[str, Any]],
    description: str,
) -> dict[str, Any]:
    bags = sum(int(line["allocated_bags"]) for line in lines)
    tonnes = sum((Decimal(str(line["allocated_tonnes"])) for line in lines), Decimal("0"))
    return {
        "group_id": group_id,
        "group_type": group_type,
        "reconciles_to_order_id": order_id,
        "description": description,
        "line_ids": [line["line_id"] for line in lines],
        "base_ids": [line["base_id"] for line in lines],
        "line_count": len(lines),
        "total_bags": bags,
        "total_tonnes": str(tonnes.quantize(TONNES_QUANTUM)),
    }


def build_reconciliation(order: dict[str, Any], line_decisions: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the immutable original manifest plus conserved dispatch/hold groups."""
    order_id = order["order_id"]
    ranked = sorted(line_decisions, key=lambda item: item["rank_position"])

    original_manifest = [
        {
            "line_id": line["line_id"],
            "rank_position": line["rank_position"],
            "base_id": line["base_id"],
            "base_name": line.get("base_name"),
            "zone_code": line.get("zone_code"),
            "variety": line.get("variety"),
            "generation": line.get("generation"),
            "original_allocated_bags": int(line["allocated_bags"]),
            "original_allocated_tonnes": str(line["allocated_tonnes"]),
            "recall_fused_score": line.get("fused_score"),
            "calibrated_prob": line.get("calibrated_prob"),
            "original_packing_state": "BAGGED_AS_ORIGINAL_MANIFEST",
        }
        for line in ranked
    ]

    ship_lines = [
        line
        for line in ranked
        if line["line_state"]
        in {LineState.SHIP_READY.value, LineState.REVIEW_RELEASED.value}
    ]
    ban_lines = [line for line in ranked if line["line_state"] == LineState.HELD_BAN.value]
    pending_lines = [
        line
        for line in ranked
        if line["line_state"]
        in {LineState.HELD_PENDING_REVIEW.value, LineState.HELD_REVIEW_REJECTED.value}
    ]

    groups: list[dict[str, Any]] = []
    if ship_lines:
        groups.append(
            _group(
                group_id=f"GRP-SHIP-{order_id}",
                group_type="SHIP_NOW_SPLIT",
                order_id=order_id,
                lines=ship_lines,
                description="合规行拆单立即发运分组，勾稽原配货单",
            )
        )
    if ban_lines:
        groups.append(
            _group(
                group_id=f"GRP-HOLD-BAN-{order_id}",
                group_type="HOLD_QUARANTINE_BAN",
                order_id=order_id,
                lines=ban_lines,
                description="命中当前生效禁运的涉疫行，就地停发并隔离",
            )
        )
    if pending_lines:
        groups.append(
            _group(
                group_id=f"GRP-REVIEW-{order_id}",
                group_type="HOLD_PENDING_REVIEW",
                order_id=order_id,
                lines=pending_lines,
                description="规则变更后待复核行，复核通过前不得发运",
            )
        )

    group_bags = sum(int(group["total_bags"]) for group in groups)
    order_bags = int(order["total_bags"])
    return {
        "original_order_id": order_id,
        "reconciliation_mode": order.get(
            "reconciliation_mode", ReconciliationMode.LINE_MANIFEST.value
        ),
        "original_manifest": original_manifest,
        "dispatch_groups": groups,
        "manifest_line_count": len(original_manifest),
        "manifest_total_bags": order_bags,
        "group_total_bags": group_bags,
        "conservation_verified": group_bags == order_bags and len(original_manifest) == len(ranked),
        "reconciliation_note": (
            "原单不删行、不改量；每个分组携带原单号与行号，仓库可按 "
            "原单行→裁定状态→分组 的链路完成对账"
        ),
    }


def _basis_text(line: dict[str, Any]) -> str:
    basis = line.get("hold_basis") or {}
    ticket = line.get("intercept_ticket") or {}
    window = ""
    if basis.get("effective_from") and basis.get("effective_to"):
        window = f"，有效期 [{basis['effective_from']} , {basis['effective_to']}) UTC"
    return (
        f"{line['line_id']} {line.get('base_id')}《{line.get('base_name', '')}》"
        f"rank{line['rank_position']} {line['allocated_bags']}袋/{line['allocated_tonnes']}t "
        f"命中 {basis.get('winning_rule_id', '?')}"
        f"（{basis.get('category', '?')} 优先级{basis.get('priority', '?')}，"
        f"{basis.get('reason_code', '?')}{window}）"
        f"，拦截单 {ticket.get('ticket_id', '?')}，"
        f"绑定 {basis.get('config_hash', '')[:12]}/v{basis.get('snapshot_version', '?')}"
    )


def build_headline(order: dict[str, Any], conclusion: dict[str, Any]) -> str:
    """Compose the operator-facing Chinese shipping conclusion + basis summary."""
    oid = order["order_id"]
    label = order.get("bag_state_label") or order.get("bag_state") or "已拆袋待发运"
    kind = conclusion["kind"]
    scope = conclusion["scope"]
    head = (
        f"配货单 {oid}（{label}；{order.get('line_count', len(conclusion['line_decisions']))} 行、"
        f"{order['total_bags']} 袋/{order['total_tonnes']}t）"
        f"当前发运结论：{kind}（停发范围 {scope}）。"
    )

    ban_lines = [
        line for line in conclusion["line_decisions"] if line["line_state"] == LineState.HELD_BAN.value
    ]
    pending_lines = [
        line
        for line in conclusion["line_decisions"]
        if line["line_state"]
        in {LineState.HELD_PENDING_REVIEW.value, LineState.HELD_REVIEW_REJECTED.value}
    ]
    released_lines = [
        line
        for line in conclusion["line_decisions"]
        if line["line_state"] == LineState.REVIEW_RELEASED.value
    ]
    ready_lines = [
        line for line in conclusion["line_decisions"] if line["line_state"] == LineState.SHIP_READY.value
    ]

    parts = [head]
    if ban_lines:
        parts.append(
            "命中新版晚疫病禁运的配货立即停发："
            + "；".join(_basis_text(line) for line in ban_lines)
            + "。"
        )
        ship_bags = sum(int(line["allocated_bags"]) for line in ready_lines + released_lines)
        parts.append(
            f"系统裁定仅停涉疫行（LINE_PARTIAL），其余合规行 "
            f"{len(ready_lines) + len(released_lines)} 行、{ship_bags} 袋按对账分组可发；"
            "原单清单完整保留以供仓库逐行对账，未整单压住排名靠前的合规基地。"
        )
    if pending_lines:
        all_rejected = all(
            line["line_state"] == LineState.HELD_REVIEW_REJECTED.value for line in pending_lines
        )
        review_state = (
            "复核驳回继续停发" if all_rejected else "规则回滚后禁运已失效但尚未通过复核"
        )
        detail = "；".join(
            f"{line['line_id']} {line['base_id']} {line['allocated_bags']}袋（{line['line_state']}）"
            for line in pending_lines
        )
        parts.append(f"{review_state}的配货行：{detail}；须经复核（APPROVE）后方可恢复发运。")
    if released_lines and not ban_lines and not pending_lines:
        review_ids = sorted(
            {(line.get("review") or {}).get("review_id") for line in released_lines if (line.get("review") or {}).get("review_id")}
        )
        reviewers = sorted(
            {
                (line.get("review") or {}).get("reviewer", "")
                for line in released_lines
                if (line.get("review") or {}).get("reviewer")
            }
        )
        parts.append(
            f"停发行已经复核通过（复核单 {review_ids}；复核人 {', '.join(reviewers)}），"
            f"{len(released_lines)} 行恢复，整单 {order['total_bags']} 袋准予发运。"
        )
    if kind == ConclusionKind.READY_TO_SHIP.value:
        parts.append("全部行均无禁运/检疫拦截，准予按原单发运。")
    if kind == ConclusionKind.FULL_HOLD.value:
        parts.append("系统裁定整单停发，全部配货行不得发运。")

    parts.append(
        f"台账有效结论绑定生效版本 v{conclusion['snapshot_version']} "
        f"config_hash={conclusion['config_hash'][:16]}…，与检疫规则生效版本一致。"
    )
    return "".join(parts)
