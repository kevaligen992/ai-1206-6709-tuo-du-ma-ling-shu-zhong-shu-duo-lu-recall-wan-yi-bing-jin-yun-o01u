"""Capacity-capped Hamilton (largest-remainder) bag and Decimal tonnage allocator."""

from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR
from typing import Sequence

from seed_potato_recall.core import ValidationError
from seed_potato_recall.lot_quota_split.contracts import (
    AllocationStatus,
    BaseQuotaAllocation,
    QuotaAllocationPlan,
)
from seed_potato_recall.tuber_ips_cal.contracts import CalibratedBaseCandidate, CalibrationPoolResult
from seed_potato_recall.tuber_query_prep.contracts import TONNES_PER_BAG, NormalizedTuberQuery


def hamilton_integer_split(
    target_bags: int,
    weights: Sequence[Decimal],
    capacities: Sequence[int],
    item_ids: Sequence[str],
) -> tuple[list[int], list[Decimal], list[bool]]:
    """Allocate integer bags conserving sum == min(target_bags, sum(capacities)).

    Uses Decimal arithmetic and iterative capacity water-filling so no base exceeds
    its available stock and no rounding residual is ever lost or double-counted.
    """
    if target_bags < 0:
        raise ValidationError("ERR_INVALID_QUANTITY", f"target_bags cannot be negative: {target_bags}")
    n = len(weights)
    if n == 0 or target_bags == 0:
        return [0] * n, [Decimal("0")] * n, [False] * n

    if not (len(capacities) == n == len(item_ids)):
        raise ValidationError("ERR_ALLOCATION_INPUT", "Mismatched lengths in quota split inputs")

    allocations = [0] * n
    exact_quotas = [Decimal("0")] * n
    remainder_flags = [False] * n
    remaining_target = min(target_bags, sum(max(0, c) for c in capacities))
    active = {i for i in range(n) if capacities[i] > 0}

    while remaining_target > 0 and active:
        active_weight = sum((weights[i] for i in active), Decimal("0"))
        if active_weight <= Decimal("0"):
            active_weight = Decimal(len(active))
            eff_weights = {i: Decimal("1") for i in active}
        else:
            eff_weights = {i: weights[i] for i in active}

        capped_hit = False
        floors: dict[int, int] = {}
        remainders: dict[int, Decimal] = {}
        for i in active:
            exact = (Decimal(remaining_target) * eff_weights[i]) / active_weight
            exact_quotas[i] = exact
            fl = int(exact.to_integral_value(rounding=ROUND_FLOOR))
            cap_left = capacities[i] - allocations[i]
            if fl >= cap_left:
                allocations[i] += cap_left
                remaining_target -= cap_left
                active.remove(i)
                capped_hit = True
                break
            floors[i] = fl
            remainders[i] = exact - Decimal(fl)

        if capped_hit:
            continue

        # No uncapped base exceeded capacity on floor; distribute floor + Hamilton remainders
        for i, fl in floors.items():
            allocations[i] += fl
        leftover = remaining_target - sum(floors.values())

        order = sorted(
            active,
            key=lambda i: (-remainders[i], -eff_weights[i], item_ids[i]),
        )
        for i in order:
            if leftover <= 0:
                break
            if allocations[i] < capacities[i]:
                allocations[i] += 1
                remainder_flags[i] = True
                leftover -= 1
        remaining_target = leftover
        if leftover == 0:
            break

        # Remove any newly filled items and continue if any capacity remains
        active = {i for i in active if allocations[i] < capacities[i]}

    return allocations, exact_quotas, remainder_flags


def allocate_cooperative_quota(
    query: NormalizedTuberQuery,
    calibration: CalibrationPoolResult,
    *,
    tonnes_per_bag: Decimal = TONNES_PER_BAG,
    min_lot_bags: int = 1,
) -> QuotaAllocationPlan:
    """Split cooperative target_bags across calibrated eligible seed-potato bases."""
    if calibration.is_ood:
        return QuotaAllocationPlan(
            request_id=query.request_id,
            status=AllocationStatus.OOD_ABORTED,
            target_bags=query.target_bags,
            target_tonnes=query.target_tonnage,
            total_allocated_bags=0,
            total_allocated_tonnes=Decimal("0.000"),
            unfulfilled_bags=query.target_bags,
            conservation_verified=True,
            allocations=(),
            diagnostics={"reason": calibration.reject_reason or "OOD_REJECTED"},
        )

    candidates: tuple[CalibratedBaseCandidate, ...] = tuple(
        c for c in calibration.candidates if c.hit.base.available_bags > 0
    )
    if not candidates:
        return QuotaAllocationPlan(
            request_id=query.request_id,
            status=AllocationStatus.EMPTY_ELIGIBLE_POOL,
            target_bags=query.target_bags,
            target_tonnes=query.target_tonnage,
            total_allocated_bags=0,
            total_allocated_tonnes=Decimal("0.000"),
            unfulfilled_bags=query.target_bags,
            conservation_verified=True,
            allocations=(),
            diagnostics={"reason": "NO_ELIGIBLE_BASES_WITH_STOCK"},
        )

    weights = [c.decimal_prob for c in candidates]
    capacities = [c.hit.base.available_bags for c in candidates]
    ids = [c.hit.base.base_id for c in candidates]

    bags_list, exact_list, rem_flags = hamilton_integer_split(
        query.target_bags,
        weights,
        capacities,
        ids,
    )

    alloc_rows: list[BaseQuotaAllocation] = []
    for cand, bags, exact_q, rem_awarded in zip(candidates, bags_list, exact_list, rem_flags):
        tonnes = (Decimal(bags) * tonnes_per_bag).quantize(Decimal("0.001"))
        alloc_rows.append(
            BaseQuotaAllocation(
                base_id=cand.hit.base.base_id,
                base_name=cand.hit.base.base_name,
                zone_code=cand.hit.base.zone_code,
                variety=cand.hit.base.variety,
                generation=cand.hit.base.generation,
                calibrated_prob=cand.decimal_prob,
                exact_quota=exact_q,
                allocated_bags=bags,
                allocated_tonnes=tonnes,
                available_bags=cand.hit.base.available_bags,
                remainder_awarded=rem_awarded,
            )
        )

    total_bags = sum(r.allocated_bags for r in alloc_rows)
    total_tonnes = sum((r.allocated_tonnes for r in alloc_rows), Decimal("0.000")).quantize(Decimal("0.001"))
    expected_bags = min(query.target_bags, sum(capacities))
    expected_tonnes = (Decimal(expected_bags) * tonnes_per_bag).quantize(Decimal("0.001"))
    unfulfilled = query.target_bags - total_bags
    conserved = (total_bags == expected_bags) and (total_tonnes == expected_tonnes)

    status = (
        AllocationStatus.FULFILLED
        if total_bags == query.target_bags
        else AllocationStatus.PARTIAL_STOCK_CONSTRAINED
    )
    small_lots = [r.base_id for r in alloc_rows if 0 < r.allocated_bags < min_lot_bags]

    return QuotaAllocationPlan(
        request_id=query.request_id,
        status=status,
        target_bags=query.target_bags,
        target_tonnes=query.target_tonnage,
        total_allocated_bags=total_bags,
        total_allocated_tonnes=total_tonnes,
        unfulfilled_bags=unfulfilled,
        conservation_verified=conserved,
        allocations=tuple(alloc_rows),
        diagnostics={
            "total_available_bags": sum(capacities),
            "small_lot_base_ids": small_lots,
            "remainder_awarded_count": sum(1 for r in alloc_rows if r.remainder_awarded),
        },
    )
