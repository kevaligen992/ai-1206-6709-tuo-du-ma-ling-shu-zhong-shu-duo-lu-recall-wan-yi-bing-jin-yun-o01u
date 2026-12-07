"""Public facade service for IPS debiasing, shifted softmax calibration, and OOD gating."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Sequence

from seed_potato_recall.base_multi_hit.contracts import BaseCandidateHit
from seed_potato_recall.core import ConfigCacheRegistry
from seed_potato_recall.tuber_ips_cal.contracts import (
    CalibrationPoolResult,
    EceBenchmarkReport,
)
from seed_potato_recall.tuber_ips_cal.ips_energy_calibrator import (
    calibrate_candidate_pool,
    compute_clipped_ips_weight,
    compute_helmholtz_free_energy,
    fit_temperature_scaling,
    quantize_probabilities_decimal,
    shifted_logsumexp,
    shifted_softmax,
)
from seed_potato_recall.tuber_query_prep.contracts import NormalizedTuberQuery


class TuberIpsCalService:
    """Calibrates eligible base scores with clipped IPS and rejects OOD queries."""

    def __init__(
        self,
        *,
        propensity_floor: float = 0.05,
        ips_max_weight: float = 20.0,
        temperature: float = 1.35,
        logit_scale: float = 6.5,
        ood_energy_threshold: float = -2.15,
        ood_domain_min_overlap: float = 0.12,
        prob_quantum: Decimal = Decimal("0.000001"),
        cache_registry: ConfigCacheRegistry | None = None,
    ) -> None:
        self.propensity_floor = propensity_floor
        self.ips_max_weight = ips_max_weight
        self.temperature = temperature
        self.logit_scale = logit_scale
        self.ood_energy_threshold = ood_energy_threshold
        self.ood_domain_min_overlap = ood_domain_min_overlap
        self.prob_quantum = prob_quantum
        self.cache_registry = cache_registry
        if self.cache_registry is not None:
            self.cache_registry.register_module("tuber_ips_cal")

    @classmethod
    def from_policy_file(
        cls,
        policy_path: str | Path,
        *,
        cache_registry: ConfigCacheRegistry | None = None,
    ) -> "TuberIpsCalService":
        """Construct calibration service from policy JSON configuration."""
        path = Path(policy_path)
        if not path.is_file():
            return cls(cache_registry=cache_registry)
        data = json.loads(path.read_text(encoding="utf-8"))
        cal = data.get("ips_calibration", {})
        return cls(
            propensity_floor=float(cal.get("propensity_floor", 0.05)),
            ips_max_weight=float(cal.get("ips_max_weight", 20.0)),
            temperature=float(cal.get("temperature", 1.35)),
            logit_scale=float(cal.get("logit_scale", 6.5)),
            ood_energy_threshold=float(cal.get("ood_energy_threshold", -2.15)),
            ood_domain_min_overlap=float(cal.get("ood_domain_min_overlap", 0.12)),
            prob_quantum=Decimal(str(cal.get("probability_quantize", "0.000001"))),
            cache_registry=cache_registry,
        )

    def calibrate(
        self,
        query: NormalizedTuberQuery,
        eligible_hits: tuple[BaseCandidateHit, ...] | list[BaseCandidateHit],
        *,
        config_hash: str,
    ) -> CalibrationPoolResult:
        """Debias position exposure, calibrate probability simplex, and gate OOD queries."""
        return calibrate_candidate_pool(
            query,
            eligible_hits,
            config_hash=config_hash,
            propensity_floor=self.propensity_floor,
            ips_max_weight=self.ips_max_weight,
            temperature=self.temperature,
            logit_scale=self.logit_scale,
            ood_energy_threshold=self.ood_energy_threshold,
            ood_domain_min_overlap=self.ood_domain_min_overlap,
            prob_quantum=self.prob_quantum,
            cache_registry=self.cache_registry,
        )

    @staticmethod
    def safe_softmax(logits: Sequence[float], *, temperature: float = 1.0) -> list[float]:
        """Expose numerically stable shifted softmax for extreme logit verification."""
        return shifted_softmax(logits, temperature=temperature)

    @staticmethod
    def safe_logsumexp(logits: Sequence[float]) -> float:
        """Expose overflow-safe LogSumExp primitive."""
        return shifted_logsumexp(logits)

    @staticmethod
    def quantize_simplex(probs: Sequence[float], *, quantum: Decimal = Decimal("0.000001")) -> list[Decimal]:
        """Quantize probabilities to fixed Decimal scale with exact unity conservation."""
        return quantize_probabilities_decimal(probs, quantum=quantum)

    def free_energy(self, logits: Sequence[float], *, temperature: float | None = None) -> float:
        """Compute Helmholtz free energy at configured or explicit temperature."""
        t = self.temperature if temperature is None else temperature
        return compute_helmholtz_free_energy(logits, temperature=t)

    def clipped_ips_weight(self, logged_propensity: float) -> tuple[float, float]:
        """Return (clipped_propensity, bounded_ips_weight) for a single base observation."""
        return compute_clipped_ips_weight(
            logged_propensity,
            propensity_floor=self.propensity_floor,
            ips_max_weight=self.ips_max_weight,
        )

    @staticmethod
    def fit_temperature(logits_matrix: Sequence[Sequence[float]], labels: Sequence[int]) -> EceBenchmarkReport:
        """Calibrate temperature T and report before/after Expected Calibration Error."""
        return fit_temperature_scaling(logits_matrix, labels)
