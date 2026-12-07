"""Validation, unit normalization, tokenization, and climate vectorization."""

from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from seed_potato_recall.core import ValidationError, utc_parse_iso
from seed_potato_recall.tuber_query_prep.contracts import (
    ALLOWED_GENERATIONS,
    TONNES_PER_BAG,
    NormalizedTuberQuery,
    TuberQueryInput,
)

DEFAULT_DOMAIN_VOCABULARY: tuple[str, ...] = (
    "马铃薯", "脱毒", "原种", "微型薯", "种薯", "晚疫病", "抗寒", "耐寒", "抗旱",
    "淀粉", "全粉", "鲜食", "炸片", "陇薯", "克新", "青薯", "费乌瑞它",
    "夏波蒂", "冀张薯", "希森", "威芋", "合作88", "紫花白", "尤金",
    "g0", "g1", "g2", "pvy", "plrv",
)

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def validate_finite_float(value: Any, field_name: str, low: float, high: float) -> float:
    """Validate numeric field is finite and within agronomic physical bounds."""
    if isinstance(value, bool) or value is None:
        raise ValidationError("ERR_MISSING_NUMERIC", f"Field '{field_name}' must be a valid number")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("ERR_INVALID_NUMERIC", f"Field '{field_name}' cannot be parsed as float: {value}") from exc
    if not math.isfinite(num):
        raise ValidationError("ERR_NON_FINITE_NUMBER", f"Field '{field_name}' must be finite (got {value})")
    if num < low or num > high:
        raise ValidationError(
            "ERR_OUT_OF_RANGE",
            f"Field '{field_name}'={num} outside physical range [{low}, {high}]",
            {"field": field_name, "value": num, "min": low, "max": high},
        )
    return num


def resolve_bags_and_tonnage(
    target_bags: Any,
    target_tonnage: Any,
    tonnes_per_bag: Decimal = TONNES_PER_BAG,
) -> tuple[int, Decimal]:
    """Normalize cooperative demand into exact integer 50kg bags and Decimal tonnage."""
    if target_bags is not None:
        if isinstance(target_bags, bool) or not isinstance(target_bags, int):
            try:
                if isinstance(target_bags, float) and not target_bags.is_integer():
                    raise ValidationError("ERR_INVALID_QUANTITY", "target_bags must be an exact positive integer")
                bags = int(target_bags)
            except (TypeError, ValueError) as exc:
                raise ValidationError("ERR_INVALID_QUANTITY", f"Invalid target_bags '{target_bags}'") from exc
        else:
            bags = target_bags
        if bags <= 0 or bags > 200_000:
            raise ValidationError(
                "ERR_INVALID_QUANTITY",
                f"target_bags must be within [1, 200000], got {bags}",
            )
        tonnage = (Decimal(bags) * tonnes_per_bag).quantize(Decimal("0.001"))
        if target_tonnage is not None:
            try:
                declared = Decimal(str(target_tonnage))
            except InvalidOperation as exc:
                raise ValidationError("ERR_INVALID_QUANTITY", f"Malformed target_tonnage '{target_tonnage}'") from exc
            if declared <= 0 or abs(declared - tonnage) > Decimal("0.001"):
                raise ValidationError(
                    "ERR_QUANTITY_MISMATCH",
                    f"target_bags={bags} ({tonnage}t) conflicts with target_tonnage={declared}t",
                )
        return bags, tonnage

    if target_tonnage is not None:
        try:
            tonnage_dec = Decimal(str(target_tonnage))
        except InvalidOperation as exc:
            raise ValidationError("ERR_INVALID_QUANTITY", f"Invalid target_tonnage '{target_tonnage}'") from exc
        if not tonnage_dec.is_finite() or tonnage_dec <= 0:
            raise ValidationError(
                "ERR_INVALID_QUANTITY",
                f"target_tonnage must be positive and finite, got '{target_tonnage}'",
            )
        bags_dec = tonnage_dec / tonnes_per_bag
        if bags_dec != bags_dec.to_integral_value():
            raise ValidationError(
                "ERR_NON_INTEGRAL_BAGS",
                f"target_tonnage={tonnage_dec}t is not an exact multiple of {tonnes_per_bag}t (50kg/bag)",
            )
        bags_int = int(bags_dec)
        if bags_int <= 0 or bags_int > 200_000:
            raise ValidationError("ERR_INVALID_QUANTITY", f"Converted bags={bags_int} out of allowed bounds")
        return bags_int, tonnage_dec.quantize(Decimal("0.001"))

    raise ValidationError("ERR_INVALID_QUANTITY", "Either target_bags or target_tonnage must be provided")


def tokenize_agronomic_text(*segments: str) -> tuple[str, ...]:
    """Tokenize Chinese agronomic terms (whole runs + bigrams) and ASCII/alphanumeric words."""
    tokens: list[str] = []
    seen: set[str] = set()
    combined = " ".join(s.strip().lower() for s in segments if s and s.strip())
    for tok in _ASCII_TOKEN_RE.findall(combined):
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    for run in _CJK_RUN_RE.findall(combined):
        if run not in seen:
            seen.add(run)
            tokens.append(run)
        if len(run) >= 2:
            for idx in range(len(run) - 1):
                bg = run[idx : idx + 2]
                if bg not in seen:
                    seen.add(bg)
                    tokens.append(bg)
    return tuple(tokens)


def compute_domain_overlap_ratio(
    tokens: tuple[str, ...],
    combined_text: str,
    vocabulary: tuple[str, ...] = DEFAULT_DOMAIN_VOCABULARY,
) -> float:
    """Measure how strongly the request matches seed-potato domain vocabulary."""
    if not tokens:
        return 0.0
    lowered = combined_text.lower()
    vocab_hits = sum(1 for term in vocabulary if term.lower() in lowered)
    token_hits = sum(1 for tok in tokens if any(tok in term.lower() or term.lower() in tok for term in vocabulary))
    combined_hits = vocab_hits + token_hits
    denom = max(len(tokens) + 4, 6)
    return min(1.0, combined_hits / denom)


def build_climate_vector(
    altitude_m: float,
    cold_tolerance_c: float,
    maturity_days: float,
    starch_pct: float,
) -> tuple[float, float, float, float]:
    """Map agronomic parameters onto normalized [0, 1]-centered feature space."""
    alt_norm = max(-0.2, min(1.5, altitude_m / 3000.0))
    cold_norm = max(-1.0, min(1.5, (-cold_tolerance_c) / 10.0))
    mat_norm = max(0.0, min(1.5, (maturity_days - 60.0) / 80.0))
    starch_norm = max(0.0, min(1.5, (starch_pct - 10.0) / 12.0))
    return (alt_norm, cold_norm, mat_norm, starch_norm)


def parse_and_normalize_query(
    raw: dict[str, Any] | TuberQueryInput,
    *,
    domain_vocabulary: tuple[str, ...] = DEFAULT_DOMAIN_VOCABULARY,
    tonnes_per_bag: Decimal = TONNES_PER_BAG,
) -> NormalizedTuberQuery:
    """Validate raw request payload and emit a normalized query contract."""
    try:
        req = raw if isinstance(raw, TuberQueryInput) else TuberQueryInput.from_dict(raw)
    except TypeError as exc:
        raise ValidationError("ERR_INVALID_PAYLOAD", str(exc)) from exc

    if not req.request_id:
        raise ValidationError("ERR_MISSING_FIELD", "Field 'request_id' is required")
    if not req.cooperative_id:
        raise ValidationError("ERR_MISSING_FIELD", "Field 'cooperative_id' is required")
    if not req.variety:
        raise ValidationError("ERR_MISSING_FIELD", "Field 'variety' is required")
    if req.generation not in ALLOWED_GENERATIONS:
        raise ValidationError(
            "ERR_INVALID_GENERATION",
            f"Generation '{req.generation}' invalid; allowed: {ALLOWED_GENERATIONS}",
            {"generation": req.generation},
        )
    if not req.destination_region:
        raise ValidationError("ERR_MISSING_FIELD", "Field 'destination_region' is required")

    cold_tol = validate_finite_float(req.cold_tolerance_min_c, "cold_tolerance_min_c", -20.0, 15.0)
    altitude = validate_finite_float(req.planting_altitude_m, "planting_altitude_m", -200.0, 5500.0)
    lat = validate_finite_float(req.latitude, "latitude", 15.0, 55.0)
    lon = validate_finite_float(req.longitude, "longitude", 70.0, 136.0)
    maturity = validate_finite_float(req.preferred_maturity_days, "preferred_maturity_days", 55.0, 160.0)
    starch = validate_finite_float(req.preferred_starch_pct, "preferred_starch_pct", 9.0, 26.0)

    bags, tonnage = resolve_bags_and_tonnage(req.target_bags, req.target_tonnage, tonnes_per_bag=tonnes_per_bag)
    parsed_ts = utc_parse_iso(req.requested_at)
    requested_at_utc = parsed_ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    tokens = tokenize_agronomic_text(req.variety, req.generation, " ".join(req.trait_tags), req.query_text)
    combined = f"{req.variety} {req.generation} {' '.join(req.trait_tags)} {req.query_text}"
    overlap = compute_domain_overlap_ratio(tokens, combined, vocabulary=domain_vocabulary)
    climate_vec = build_climate_vector(altitude, cold_tol, maturity, starch)

    warnings: list[str] = []
    if altitude > 3500.0:
        warnings.append("HIGH_ALTITUDE_EXTREME_ZONE")
    if cold_tol < -8.0:
        warnings.append("SEVERE_FROST_TOLERANCE_DEMAND")

    return NormalizedTuberQuery(
        request_id=req.request_id,
        cooperative_id=req.cooperative_id,
        variety=req.variety,
        generation=req.generation,
        cold_tolerance_min_c=cold_tol,
        planting_altitude_m=altitude,
        target_bags=bags,
        target_tonnage=tonnage,
        destination_region=req.destination_region,
        latitude=lat,
        longitude=lon,
        requested_at_utc=requested_at_utc,
        trait_tags=req.trait_tags,
        query_text=req.query_text,
        lexical_tokens=tokens,
        climate_vector=climate_vec,
        domain_overlap_ratio=overlap,
        strict_variety_match=req.strict_variety_match,
        warnings=tuple(warnings),
    )
