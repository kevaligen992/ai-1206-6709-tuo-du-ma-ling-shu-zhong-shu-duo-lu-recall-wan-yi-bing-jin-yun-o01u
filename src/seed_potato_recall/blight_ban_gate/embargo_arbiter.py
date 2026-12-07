"""Priority-ordered phytosanitary arbitration and half-open UTC window evaluation."""

from __future__ import annotations

import hashlib
from datetime import datetime

from seed_potato_recall.base_multi_hit.contracts import BaseCandidateHit, SeedTuberBaseRecord
from seed_potato_recall.blight_ban_gate.contracts import (
    GateDecisionSummary,
    QuarantineGateVerdict,
    QuarantineInterceptTicket,
)
from seed_potato_recall.core import ConfigCacheRegistry, in_half_open_utc, utc_parse_iso
from seed_potato_recall.quarantine_vault.contracts import PRIORITY_WEIGHTS, QuarantineRule
from seed_potato_recall.tuber_query_prep.contracts import NormalizedTuberQuery


def _zone_matches(rule: QuarantineRule, base_zone: str, dest_region: str, *, include_destination: bool = True) -> bool:
    zones = set(rule.target_zones)
    if "*" in zones:
        return True
    if base_zone in zones:
        return True
    # The recall pipeline adjudicates a cooperative request whose destination may
    # itself be a controlled corridor; order-line dispatch adjudication evaluates
    # each allocated lot by its origin base zone only (include_destination=False).
    return bool(include_destination and dest_region in zones)


def _rule_triggers(
    rule: QuarantineRule,
    base: SeedTuberBaseRecord,
    dest_region: str,
    moment: datetime,
    *,
    include_destination: bool = True,
) -> bool:
    if not _zone_matches(rule, base.zone_code, dest_region, include_destination=include_destination):
        return False
    if "*" not in rule.affected_generations and base.generation not in rule.affected_generations:
        return False
    start = utc_parse_iso(rule.effective_from)
    end = utc_parse_iso(rule.effective_to)
    if not in_half_open_utc(moment, start, end):
        return False

    if rule.action == "BLOCK":
        return True
    if rule.action == "BLOCK_ON_EXCEED":
        virus_exceeded = rule.max_virus_rate_pct is not None and base.virus_rate_pct > rule.max_virus_rate_pct
        frost_exceeded = rule.min_corridor_temp_c is not None and base.corridor_temp_c < rule.min_corridor_temp_c
        return virus_exceeded or frost_exceeded
    if rule.action == "ALLOW_WITH_CERT":
        if rule.max_virus_rate_pct is not None and base.virus_rate_pct > rule.max_virus_rate_pct:
            return False
        return True
    return False


def arbitrate_base_against_rules(
    base: SeedTuberBaseRecord,
    *,
    destination_region: str,
    requested_at_utc: str,
    rules: tuple[QuarantineRule, ...] | list[QuarantineRule],
    config_hash: str,
    match_destination: bool = True,
) -> QuarantineGateVerdict:
    """Evaluate all rules independently of input ordering and pick highest-priority winner.

    ``match_destination=False`` restricts zone targeting to the base/origin zone,
    which is the correct semantics for adjudicating already-allocated order lines.
    """
    moment = utc_parse_iso(requested_at_utc)
    # Sort explicitly by canonical domain priority DESC, then rule_id ASC so input list order never leaks
    ordered_rules = sorted(
        rules,
        key=lambda r: (-PRIORITY_WEIGHTS.get(r.category, 0), r.rule_id),
    )

    matched: list[QuarantineRule] = [
        rule
        for rule in ordered_rules
        if _rule_triggers(
            rule,
            base,
            destination_region,
            moment,
            include_destination=match_destination,
        )
    ]

    if not matched:
        return QuarantineGateVerdict(
            base_id=base.base_id,
            allowed=True,
            winning_rule_id="IMPLICIT-ALLOW",
            category="default",
            priority=0,
            reason_code="OK_NO_MATCHING_BAN",
            matched_rule_ids=(),
            shadowed_rule_ids=(),
            config_hash=config_hash,
        )

    winner = matched[0]
    shadowed = tuple(r.rule_id for r in matched[1:])
    allowed = winner.action == "ALLOW_WITH_CERT"
    return QuarantineGateVerdict(
        base_id=base.base_id,
        allowed=allowed,
        winning_rule_id=winner.rule_id,
        category=winner.category,
        priority=PRIORITY_WEIGHTS.get(winner.category, winner.priority),
        reason_code=winner.reason_code,
        matched_rule_ids=tuple(r.rule_id for r in matched),
        shadowed_rule_ids=shadowed,
        config_hash=config_hash,
    )


def build_intercept_ticket(
    *,
    request_id: str,
    base: SeedTuberBaseRecord,
    destination_region: str,
    evaluated_at_utc: str,
    verdict: QuarantineGateVerdict,
) -> QuarantineInterceptTicket:
    """Construct a deterministic quarantine intercept ticket for a blocked base."""
    digest = hashlib.sha256(
        f"{request_id}:{base.base_id}:{verdict.winning_rule_id}:{verdict.config_hash}".encode("utf-8")
    ).hexdigest()[:12].upper()
    conflict_notes = (
        f"Priority {verdict.priority} ({verdict.category}) overrode shadowed rules: {', '.join(verdict.shadowed_rule_ids)}"
        if verdict.shadowed_rule_ids
        else f"Single active rule matched at priority {verdict.priority} ({verdict.category})"
    )
    return QuarantineInterceptTicket(
        ticket_id=f"TKT-{digest}",
        base_id=base.base_id,
        base_name=base.base_name,
        zone_code=base.zone_code,
        destination_region=destination_region,
        winning_rule_id=verdict.winning_rule_id,
        category=verdict.category,
        priority=verdict.priority,
        reason_code=verdict.reason_code,
        shadowed_rule_ids=verdict.shadowed_rule_ids,
        conflict_notes=conflict_notes,
        config_hash=verdict.config_hash,
        evaluated_at_utc=evaluated_at_utc,
    )


def evaluate_candidate_pool(
    query: NormalizedTuberQuery,
    hits: tuple[BaseCandidateHit, ...] | list[BaseCandidateHit],
    *,
    rules: tuple[QuarantineRule, ...] | list[QuarantineRule],
    config_hash: str,
    snapshot_version: int,
    cache_registry: ConfigCacheRegistry | None = None,
) -> GateDecisionSummary:
    """Filter recalled candidate bases through quarantine gate with config_hash caching."""
    eligible: list[BaseCandidateHit] = []
    tickets: list[QuarantineInterceptTicket] = []
    verdicts: list[QuarantineGateVerdict] = []
    cache_hits = 0
    cache_misses = 0
    conflict_count = 0

    if cache_registry is not None:
        cache_registry.register_module("blight_ban_gate")

    for hit in hits:
        base = hit.base
        cache_key = (
            f"{base.base_id}:{base.zone_code}:{base.generation}:"
            f"{base.virus_rate_pct}:{base.corridor_temp_c}:{query.destination_region}:{query.requested_at_utc}"
        )
        verdict: QuarantineGateVerdict | None = None
        if cache_registry is not None:
            cached = cache_registry.get("blight_ban_gate", cache_key, config_hash)
            if isinstance(cached, QuarantineGateVerdict):
                verdict = QuarantineGateVerdict(
                    base_id=cached.base_id,
                    allowed=cached.allowed,
                    winning_rule_id=cached.winning_rule_id,
                    category=cached.category,
                    priority=cached.priority,
                    reason_code=cached.reason_code,
                    matched_rule_ids=cached.matched_rule_ids,
                    shadowed_rule_ids=cached.shadowed_rule_ids,
                    config_hash=cached.config_hash,
                    cache_hit=True,
                )
                cache_hits += 1

        if verdict is None:
            cache_misses += 1
            verdict = arbitrate_base_against_rules(
                base,
                destination_region=query.destination_region,
                requested_at_utc=query.requested_at_utc,
                rules=rules,
                config_hash=config_hash,
            )
            if cache_registry is not None:
                cache_registry.put("blight_ban_gate", cache_key, config_hash, verdict)

        if verdict.shadowed_rule_ids:
            conflict_count += 1
        verdicts.append(verdict)

        if verdict.allowed:
            eligible.append(hit)
        else:
            tickets.append(
                build_intercept_ticket(
                    request_id=query.request_id,
                    base=base,
                    destination_region=query.destination_region,
                    evaluated_at_utc=query.requested_at_utc,
                    verdict=verdict,
                )
            )

    return GateDecisionSummary(
        request_id=query.request_id,
        config_hash=config_hash,
        snapshot_version=snapshot_version,
        eligible_hits=tuple(eligible),
        intercept_tickets=tuple(tickets),
        verdicts=tuple(verdicts),
        cache_hits=cache_hits,
        cache_misses=cache_misses,
        conflict_count=conflict_count,
        metadata={
            "rule_count": len(rules),
            "evaluated_at_utc": query.requested_at_utc,
        },
    )
