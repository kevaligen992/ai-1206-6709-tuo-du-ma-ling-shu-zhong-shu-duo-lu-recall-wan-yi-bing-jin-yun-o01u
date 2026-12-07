"""Public facade service for largest-remainder bag and tonnage quota allocation."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

from seed_potato_recall.lot_quota_split.contracts import QuotaAllocationPlan
from seed_potato_recall.lot_quota_split.hamilton_allocator import (
    allocate_cooperative_quota,
    hamilton_integer_split,
)
from seed_potato_recall.tuber_ips_cal.contracts import CalibrationPoolResult
from seed_potato_recall.tuber_query_prep.contracts import TONNES_PER_BAG, NormalizedTuberQuery


class LotQuotaSplitService:
    """Distributes integer seed-potato bags across calibrated bases conserving total demand."""

    def __init__(
        self,
        *,
        tonnes_per_bag: Decimal = TONNES_PER_BAG,
        min_lot_bags: int = 10,
    ) -> None:
        self.tonnes_per_bag = tonnes_per_bag
        self.min_lot_bags = min_lot_bags

    @classmethod
    def from_policy_file(cls, policy_path: str | Path) -> "LotQuotaSplitService":
        """Load bag-to-tonne ratio and minimum lot threshold from policy JSON."""
        path = Path(policy_path)
        if not path.is_file():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        quota_cfg = data.get("quota_allocation", {})
        return cls(
            tonnes_per_bag=Decimal(str(data.get("tonnes_per_bag", str(TONNES_PER_BAG)))),
            min_lot_bags=int(quota_cfg.get("min_lot_bags", 10)),
        )

    def allocate(
        self,
        query: NormalizedTuberQuery,
        calibration: CalibrationPoolResult,
    ) -> QuotaAllocationPlan:
        """Allocate integer 50kg bags and Decimal tonnes across calibrated eligible bases."""
        return allocate_cooperative_quota(
            query,
            calibration,
            tonnes_per_bag=self.tonnes_per_bag,
            min_lot_bags=self.min_lot_bags,
        )

    @staticmethod
    def split_raw(
        target_bags: int,
        weights: Sequence[Decimal],
        capacities: Sequence[int],
        item_ids: Sequence[str],
    ) -> list[dict[str, Any]]:
        """Direct Hamilton split helper returning per-item bag & tonnage rows."""
        bags_list, exact_list, rem_flags = hamilton_integer_split(target_bags, weights, capacities, item_ids)
        return [
            {
                "item_id": item_id,
                "allocated_bags": bags,
                "exact_quota": str(exact_q.quantize(Decimal("0.0001"))),
                "remainder_awarded": flag,
            }
            for item_id, bags, exact_q, flag in zip(item_ids, bags_list, exact_list, rem_flags)
        ]

    def verify_conservation(self, plan: QuotaAllocationPlan) -> dict[str, Any]:
        """Recompute bag and Decimal tonnage conservation invariants for an allocation plan."""
        sum_bags = sum(row.allocated_bags for row in plan.allocations)
        sum_tonnes = sum((row.allocated_tonnes for row in plan.allocations), Decimal("0.000")).quantize(
            Decimal("0.001")
        )
        expected_tonnes = (Decimal(sum_bags) * self.tonnes_per_bag).quantize(Decimal("0.001"))
        bags_match = sum_bags == plan.total_allocated_bags and (sum_bags + plan.unfulfilled_bags == plan.target_bags)
        tonnes_match = sum_tonnes == plan.total_allocated_tonnes == expected_tonnes
        within_cap = all(0 <= row.allocated_bags <= row.available_bags for row in plan.allocations)
        return {
            "request_id": plan.request_id,
            "bags_conserved": bags_match,
            "tonnes_conserved": tonnes_match,
            "within_stock_capacity": within_cap,
            "all_invariants_ok": bags_match and tonnes_match and within_cap and plan.conservation_verified,
        }
