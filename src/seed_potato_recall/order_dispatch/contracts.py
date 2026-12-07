"""Data contracts for bagged seed-potato order dispatch adjudication and review."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class OrderLifecycleStatus(str, Enum):
    """Physical warehouse state of a distribution order (配货单)."""

    BAGGED_PENDING_SHIPMENT = "BAGGED_PENDING_SHIPMENT"  # 已拆袋分装、待发运
    SHIPPED = "SHIPPED"
    CANCELLED = "CANCELLED"


class LineState(str, Enum):
    """Per-allocation-line dispatch state after version-bound adjudication."""

    SHIP_READY = "SHIP_READY"  # 检疫裁决放行且无未决停发
    HELD_BAN = "HELD_BAN"  # 命中当前生效禁运，立即停发
    HELD_PENDING_REVIEW = "HELD_PENDING_REVIEW"  # 规则变更/回滚后禁运已消失，但复核未通过
    HELD_REVIEW_REJECTED = "HELD_REVIEW_REJECTED"  # 复核驳回，继续停发
    REVIEW_RELEASED = "REVIEW_RELEASED"  # 复核通过，恢复发运


class ConclusionKind(str, Enum):
    """Order-level shipping conclusion (发运结论)."""

    READY_TO_SHIP = "READY_TO_SHIP"  # 全部行可发
    PARTIAL_HOLD = "PARTIAL_HOLD"  # 部分行命中禁运，行级停发
    FULL_HOLD = "FULL_HOLD"  # 整单停发
    REVIEW_PENDING = "REVIEW_PENDING"  # 停发解除条件未满足，等待复核
    RELEASED_AFTER_REVIEW = "RELEASED_AFTER_REVIEW"  # 复核通过后恢复整单发运


class StopScope(str, Enum):
    """System-adjudicated scope of a stop-shipment decision (停发范围)."""

    NONE = "NONE"
    LINE_PARTIAL = "LINE_PARTIAL"  # 仅停涉疫配货行，原单清单与对账分组保留
    WHOLE_ORDER = "WHOLE_ORDER"  # 整单停发


class ReconciliationMode(str, Enum):
    """How the warehouse reconciles the physical order against the original manifest."""

    LINE_MANIFEST = "LINE_MANIFEST"  # 按配货行逐行对账（默认，支持行级拆分发运）
    ORDER_SEALED = "ORDER_SEALED"  # 整单封签不可拆分，任一命中即整单停发


REVIEW_DECISIONS: tuple[str, ...] = ("APPROVE", "REJECT")

# States that keep a line from being dispatched right now.
NON_DISPATCHABLE_STATES: frozenset[str] = frozenset(
    {
        LineState.HELD_BAN.value,
        LineState.HELD_PENDING_REVIEW.value,
        LineState.HELD_REVIEW_REJECTED.value,
    }
)


@dataclass(frozen=True)
class ReviewSubmissionResult:
    """Outcome of a (possibly retried) order review submission."""

    review: dict[str, Any]
    conclusion: dict[str, Any]
    replayed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "review": self.review,
            "conclusion": self.conclusion,
            "replayed": self.replayed,
        }


@dataclass(frozen=True)
class OrderStatusView:
    """Ledger query view: order manifest plus the effective version-bound conclusion."""

    order: dict[str, Any]
    active_snapshot: dict[str, Any] | None
    effective_conclusion: dict[str, Any] | None
    version_consistent: bool
    conclusion_history: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    reviews: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    headline: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "order": self.order,
            "active_snapshot": self.active_snapshot,
            "effective_conclusion": self.effective_conclusion,
            "version_consistent": self.version_consistent,
            "conclusion_history": list(self.conclusion_history),
            "reviews": list(self.reviews),
            "headline": self.headline,
        }
