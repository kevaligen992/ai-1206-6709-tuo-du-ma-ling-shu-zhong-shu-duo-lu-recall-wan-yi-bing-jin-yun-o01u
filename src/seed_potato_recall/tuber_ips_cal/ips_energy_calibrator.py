"""Shifted LogSumExp/Softmax, clipped IPS weighting, ECE fitting, and OOD energy gate."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Sequence

from seed_potato_recall.base_multi_hit.contracts import BaseCandidateHit
from seed_potato_recall.core import ConfigCacheRegistry, ValidationError
from seed_potato_recall.tuber_ips_cal.contracts import (
    CalibratedBaseCandidate,
    CalibrationPoolResult,
    CalibrationStatus,
    EceBenchmarkReport,
)
from seed_potato_recall.tuber_query_prep.contracts import NormalizedTuberQuery


def shifted_logsumexp(logits: Sequence[float]) -> float:
    """Overflow/underflow-safe LogSumExp via max-logit shift."""
    if not logits:
        raise ValidationError("ERR_EMPTY_LOGITS", "Cannot compute LogSumExp over empty logits")
    for val in logits:
        if not math.isfinite(val):
            raise ValidationError("ERR_NON_FINITE_LOGIT", f"Non-finite logit encountered: {val}")
    max_val = max(logits)
    sum_exp = sum(math.exp(x - max_val) for x in logits)
    return max_val + math.log(sum_exp)


def shifted_softmax(logits: Sequence[float], *, temperature: float = 1.0) -> list[float]:
    """Numerically stable temperature-scaled softmax invariant to constant shifts."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValidationError("ERR_INVALID_TEMPERATURE", f"Temperature must be positive finite, got {temperature}")
    if not logits:
        return []
    scaled = [x / temperature for x in logits]
    lse = shifted_logsumexp(scaled)
    probs = [math.exp(s - lse) for s in scaled]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        uniform = 1.0 / len(probs)
        return [uniform for _ in probs]
    return [p / total for p in probs]


def quantize_probabilities_decimal(
    probs: Sequence[float],
    *,
    quantum: Decimal = Decimal("0.000001"),
) -> list[Decimal]:
    """Convert float probabilities to fixed-precision Decimals summing strictly to 1.000000."""
    if not probs:
        return []
    raw_decimals = [Decimal(str(p)) for p in probs]
    floored: list[Decimal] = []
    remainders: list[tuple[Decimal, int]] = []
    scale_unit = quantum

    for idx, dec_p in enumerate(raw_decimals):
        units = (dec_p / scale_unit).to_integral_value(rounding=ROUND_HALF_UP)
        q_val = units * scale_unit
        floored.append(q_val)
        remainders.append((dec_p - q_val, idx))

    residual = Decimal("1") - sum(floored, Decimal("0"))
    steps = int((residual / scale_unit).to_integral_value(rounding=ROUND_HALF_UP))
    if steps > 0:
        order = sorted(range(len(probs)), key=lambda i: (-remainders[i][0], -raw_decimals[i], i))
        for k in range(steps):
            target = order[k % len(order)]
            floored[target] += scale_unit
    elif steps < 0:
        order = sorted(range(len(probs)), key=lambda i: (remainders[i][0], -raw_decimals[i], i))
        remaining = -steps
        idx_pos = 0
        while remaining > 0 and order:
            target = order[idx_pos % len(order)]
            if floored[target] >= scale_unit:
                floored[target] -= scale_unit
                remaining -= 1
            idx_pos += 1
    return floored


def compute_clipped_ips_weight(
    logged_propensity: float,
    *,
    propensity_floor: float = 0.05,
    ips_max_weight: float = 20.0,
) -> tuple[float, float]:
    """Compute clipped propensity and bounded Inverse Propensity Scoring weight."""
    safe_raw = max(0.0, float(logged_propensity)) if math.isfinite(logged_propensity) else 0.0
    clipped_p = max(safe_raw, propensity_floor)
    raw_ips = 1.0 / clipped_p
    bounded_ips = min(raw_ips, ips_max_weight)
    return clipped_p, bounded_ips


def compute_helmholtz_free_energy(logits: Sequence[float], *, temperature: float = 1.0) -> float:
    """Compute Helmholtz free energy E(x) = -T * LogSumExp(logits / T)."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValidationError("ERR_INVALID_TEMPERATURE", f"Temperature must be positive finite, got {temperature}")
    scaled = [x / temperature for x in logits]
    return -temperature * shifted_logsumexp(scaled)


def compute_binary_ece(
    confidences: Sequence[float],
    labels: Sequence[int],
    *,
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error across equal-width confidence bins."""
    if not confidences or len(confidences) != len(labels):
        return 0.0
    n = len(confidences)
    ece = 0.0
    for b in range(num_bins):
        low = b / num_bins
        high = (b + 1) / num_bins
        indices = [
            i
            for i, c in enumerate(confidences)
            if (low <= c <= high if b == num_bins - 1 else low <= c < high)
        ]
        if not indices:
            continue
        avg_conf = sum(confidences[i] for i in indices) / len(indices)
        avg_acc = sum(labels[i] for i in indices) / len(indices)
        ece += (len(indices) / n) * abs(avg_acc - avg_conf)
    return ece


def fit_temperature_scaling(
    logits_matrix: Sequence[Sequence[float]],
    labels: Sequence[int],
    *,
    num_bins: int = 10,
) -> EceBenchmarkReport:
    """Optimize scalar temperature T > 0 minimizing NLL and compare before/after ECE."""
    if not logits_matrix or len(logits_matrix) != len(labels):
        return EceBenchmarkReport(0.0, 0.0, 1.0, 0, num_bins)

    def _nll(temp: float) -> float:
        total = 0.0
        for row, lbl in zip(logits_matrix, labels):
            probs = shifted_softmax(row, temperature=temp)
            p_true = max(1e-12, probs[lbl])
            total -= math.log(p_true)
        return total / len(labels)

    best_t = 1.0
    best_nll = _nll(1.0)
    # Coarse grid + local refinement
    for step in range(5, 81):
        cand_t = step * 0.1
        loss = _nll(cand_t)
        if loss < best_nll:
            best_nll = loss
            best_t = cand_t
    low_t = max(0.1, best_t - 0.15)
    high_t = best_t + 0.15
    for step in range(0, 61):
        cand_t = low_t + (high_t - low_t) * (step / 60.0)
        loss = _nll(cand_t)
        if loss < best_nll:
            best_nll = loss
            best_t = cand_t

    uncal_confs: list[float] = []
    uncal_hits: list[int] = []
    cal_confs: list[float] = []
    cal_hits: list[int] = []

    for row, lbl in zip(logits_matrix, labels):
        p0 = shifted_softmax(row, temperature=1.0)
        pred0 = max(range(len(p0)), key=lambda i: p0[i])
        uncal_confs.append(p0[pred0])
        uncal_hits.append(1 if pred0 == lbl else 0)

        pt = shifted_softmax(row, temperature=best_t)
        predt = max(range(len(pt)), key=lambda i: pt[i])
        cal_confs.append(pt[predt])
        cal_hits.append(1 if predt == lbl else 0)

    return EceBenchmarkReport(
        uncalibrated_ece=compute_binary_ece(uncal_confs, uncal_hits, num_bins=num_bins),
        calibrated_ece=compute_binary_ece(cal_confs, cal_hits, num_bins=num_bins),
        optimal_temperature=best_t,
        sample_count=len(labels),
        num_bins=num_bins,
    )


def calibrate_candidate_pool(
    query: NormalizedTuberQuery,
    eligible_hits: tuple[BaseCandidateHit, ...] | list[BaseCandidateHit],
    *,
    config_hash: str,
    propensity_floor: float = 0.05,
    ips_max_weight: float = 20.0,
    temperature: float = 1.35,
    logit_scale: float = 6.5,
    ood_energy_threshold: float = -2.15,
    ood_domain_min_overlap: float = 0.12,
    prob_quantum: Decimal = Decimal("0.000001"),
    cache_registry: ConfigCacheRegistry | None = None,
) -> CalibrationPoolResult:
    """Apply clipped IPS debiasing, shifted softmax calibration, and Helmholtz OOD check."""
    if cache_registry is not None:
        cache_registry.register_module("tuber_ips_cal")
        sig = ",".join(h.base.base_id for h in eligible_hits)
        cache_key = f"{query.request_id}:{query.domain_overlap_ratio:.4f}:{sig}"
        cached = cache_registry.get("tuber_ips_cal", cache_key, config_hash)
        if isinstance(cached, CalibrationPoolResult):
            return CalibrationPoolResult(
                request_id=cached.request_id,
                config_hash=cached.config_hash,
                status=cached.status,
                is_ood=cached.is_ood,
                reject_reason=cached.reject_reason,
                helmholtz_free_energy=cached.helmholtz_free_energy,
                ood_energy_threshold=cached.ood_energy_threshold,
                temperature=cached.temperature,
                decimal_prob_sum=cached.decimal_prob_sum,
                candidates=cached.candidates,
                cache_hit=True,
                diagnostics=cached.diagnostics,
            )

    if not eligible_hits:
        result = CalibrationPoolResult(
            request_id=query.request_id,
            config_hash=config_hash,
            status=CalibrationStatus.EMPTY_ELIGIBLE_POOL,
            is_ood=False,
            reject_reason="EMPTY_ELIGIBLE_POOL",
            helmholtz_free_energy=0.0,
            ood_energy_threshold=ood_energy_threshold,
            temperature=temperature,
            decimal_prob_sum=Decimal("0"),
            candidates=(),
            cache_hit=False,
            diagnostics={"domain_overlap_ratio": query.domain_overlap_ratio},
        )
        return result

    # Domain prior shifts OOD queries toward positive/weak Helmholtz free energy
    domain_prior = 6.0 * (min(query.domain_overlap_ratio, 0.35) / 0.35 - 1.0)
    raw_logits: list[float] = []
    ips_meta: list[tuple[float, float]] = []

    for hit in eligible_hits:
        clipped_p, ips_w = compute_clipped_ips_weight(
            hit.base.logged_propensity,
            propensity_floor=propensity_floor,
            ips_max_weight=ips_max_weight,
        )
        agro_bonus = 1.25 * hit.quantile_scores.get("agronomic_trait_inverted", 0.0)
        logit = logit_scale * hit.fused_score + math.log(1.0 + ips_w) + agro_bonus + domain_prior
        raw_logits.append(logit)
        ips_meta.append((clipped_p, ips_w))

    free_energy = compute_helmholtz_free_energy(raw_logits, temperature=temperature)
    is_ood = (free_energy > ood_energy_threshold) or (query.domain_overlap_ratio < ood_domain_min_overlap)

    if is_ood:
        result = CalibrationPoolResult(
            request_id=query.request_id,
            config_hash=config_hash,
            status=CalibrationStatus.OOD_REJECTED,
            is_ood=True,
            reject_reason="OOD_NON_SEED_TUBER_QUERY",
            helmholtz_free_energy=free_energy,
            ood_energy_threshold=ood_energy_threshold,
            temperature=temperature,
            decimal_prob_sum=Decimal("0"),
            candidates=(),
            cache_hit=False,
            diagnostics={
                "domain_overlap_ratio": round(query.domain_overlap_ratio, 6),
                "ood_domain_min_overlap": ood_domain_min_overlap,
                "max_raw_logit": round(max(raw_logits), 6),
            },
        )
        if cache_registry is not None:
            sig = ",".join(h.base.base_id for h in eligible_hits)
            cache_registry.put("tuber_ips_cal", f"{query.request_id}:{query.domain_overlap_ratio:.4f}:{sig}", config_hash, result)
        return result

    float_probs = shifted_softmax(raw_logits, temperature=temperature)
    dec_probs = quantize_probabilities_decimal(float_probs, quantum=prob_quantum)
    decimal_sum = sum(dec_probs, Decimal("0"))

    paired = sorted(
        zip(eligible_hits, ips_meta, raw_logits, float_probs, dec_probs),
        key=lambda row: (-row[3], -row[2], row[0].base.base_id),
    )

    calibrated = tuple(
        CalibratedBaseCandidate(
            hit=hit,
            raw_propensity=hit.base.logged_propensity,
            clipped_propensity=meta[0],
            ips_weight=meta[1],
            raw_logit=logit,
            calibrated_prob=f_prob,
            decimal_prob=d_prob,
            calibrated_rank=rank,
        )
        for rank, (hit, meta, logit, f_prob, d_prob) in enumerate(paired, start=1)
    )

    result = CalibrationPoolResult(
        request_id=query.request_id,
        config_hash=config_hash,
        status=CalibrationStatus.CALIBRATED,
        is_ood=False,
        reject_reason=None,
        helmholtz_free_energy=free_energy,
        ood_energy_threshold=ood_energy_threshold,
        temperature=temperature,
        decimal_prob_sum=decimal_sum,
        candidates=calibrated,
        cache_hit=False,
        diagnostics={
            "domain_overlap_ratio": round(query.domain_overlap_ratio, 6),
            "float_prob_sum": round(sum(float_probs), 12),
            "max_ips_weight": round(max(m[1] for m in ips_meta), 6),
        },
    )
    if cache_registry is not None:
        sig = ",".join(h.base.base_id for h in eligible_hits)
        cache_registry.put("tuber_ips_cal", f"{query.request_id}:{query.domain_overlap_ratio:.4f}:{sig}", config_hash, result)
    return result
