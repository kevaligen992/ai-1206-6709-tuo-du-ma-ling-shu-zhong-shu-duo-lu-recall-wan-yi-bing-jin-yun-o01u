"""Three heterogeneous recall paths, Welford standardization, and quantile/RRF fusion."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Iterable

from seed_potato_recall.base_multi_hit.contracts import (
    BaseCandidateHit,
    MultiPathRecallResult,
    PoolStatus,
    RecallEvaluationSummary,
    SeedTuberBaseRecord,
)
from seed_potato_recall.tuber_query_prep.contracts import NormalizedTuberQuery

PATH_AGRONOMIC = "agronomic_trait_inverted"
PATH_CLIMATE = "altitude_climate_vector"
PATH_PROXIMITY = "cold_storage_proximity"

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASC_RE = re.compile(r"[a-z0-9_]+")


def tokenize_base_record(base: SeedTuberBaseRecord) -> list[str]:
    """Extract normalized agronomic tokens for inverted-index scoring."""
    raw_segments = [base.variety, *base.variety_aliases, base.generation, *base.trait_tags, base.zone_code]
    text = " ".join(s.strip().lower() for s in raw_segments if s and s.strip())
    tokens: list[str] = []
    tokens.extend(_ASC_RE.findall(text))
    for run in _CJK_RE.findall(text):
        tokens.append(run)
        if len(run) >= 2:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    return tokens


def base_climate_vector(base: SeedTuberBaseRecord) -> tuple[float, float, float, float]:
    """Map base agronomic telemetry into the same 4D space as NormalizedTuberQuery."""
    alt_norm = max(-0.2, min(1.5, base.altitude_m / 3000.0))
    cold_norm = max(-1.0, min(1.5, (-base.cold_tolerance_c) / 10.0))
    mat_norm = max(0.0, min(1.5, (base.maturity_days - 60.0) / 80.0))
    starch_norm = max(0.0, min(1.5, (base.starch_pct - 10.0) / 12.0))
    return (alt_norm, cold_norm, mat_norm, starch_norm)


def cosine_similarity(vec_a: tuple[float, ...], vec_b: tuple[float, ...]) -> float:
    """Compute cosine similarity in [-1, 1] with zero-norm safe fallback."""
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    val = dot / (norm_a * norm_b)
    return max(-1.0, min(1.0, val))


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two geographic coordinates in kilometers."""
    radius_km = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * radius_km * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def welford_mean_std(values: Iterable[float], eps: float = 1e-9) -> tuple[float, float]:
    """Single-pass Welford mean and stabilized standard deviation (no catastrophic cancellation)."""
    count = 0
    mean = 0.0
    m2 = 0.0
    for x in values:
        count += 1
        delta = x - mean
        mean += delta / count
        delta2 = x - mean
        m2 += delta * delta2
    if count == 0:
        return 0.0, math.sqrt(eps)
    variance = max(0.0, m2 / count)
    return mean, math.sqrt(variance + eps)


class AgronomicInvertedIndex:
    """BM25-style inverted index over seed-potato base varieties, generations, and traits."""

    def __init__(self, bases: list[SeedTuberBaseRecord]) -> None:
        self.bases = bases
        self.doc_tokens: dict[str, Counter[str]] = {}
        self.doc_len: dict[str, int] = {}
        self.postings: dict[str, set[str]] = defaultdict(set)
        total_len = 0
        for base in bases:
            toks = tokenize_base_record(base)
            self.doc_tokens[base.base_id] = Counter(toks)
            self.doc_len[base.base_id] = len(toks)
            total_len += len(toks)
            for tok in set(toks):
                self.postings[tok].add(base.base_id)
        self.num_docs = len(bases)
        self.avg_dl = (total_len / self.num_docs) if self.num_docs > 0 else 1.0

    def score_base(self, query: NormalizedTuberQuery, base: SeedTuberBaseRecord) -> float:
        """Return unbounded positive BM25 + exact variety/generation match score."""
        if self.num_docs == 0:
            return 0.0
        tf_map = self.doc_tokens[base.base_id]
        dl = max(1, self.doc_len[base.base_id])
        k1 = 1.4
        b = 0.65
        score = 0.0
        for q_tok in query.lexical_tokens:
            df = len(self.postings.get(q_tok, ()))
            if df == 0:
                continue
            tf = tf_map.get(q_tok, 0)
            if tf == 0:
                continue
            idf = math.log(1.0 + (self.num_docs - df + 0.5) / (df + 0.5))
            denom = tf + k1 * (1.0 - b + b * (dl / self.avg_dl))
            score += idf * (tf * (k1 + 1.0)) / denom

        q_var = query.variety.strip().lower()
        b_vars = {base.variety.strip().lower(), *(a.strip().lower() for a in base.variety_aliases)}
        if q_var in b_vars:
            score += 8.5
        if query.generation == base.generation:
            score += 4.0
        elif query.generation == "G1" and base.generation == "G0":
            score += 1.5
        return score


def compute_quantile_and_rrf(
    scored_ids: list[tuple[str, float]],
    *,
    rrf_k: int = 30,
) -> tuple[dict[str, float], dict[str, float]]:
    """Convert raw path scores into monotonic quantile [0, 1] and RRF scores.

    Both outputs depend solely on descending score rank (with deterministic base_id tie-break),
    guaranteeing strict invariance to positive multiplicative scaling of any single path.
    """
    n = len(scored_ids)
    if n == 0:
        return {}, {}
    ordered = sorted(scored_ids, key=lambda item: (-item[1], item[0]))
    quantiles: dict[str, float] = {}
    rrf_scores: dict[str, float] = {}

    # Average tied ranks so exact ties stay symmetric and invariant
    idx = 0
    while idx < n:
        end = idx + 1
        while end < n and abs(ordered[end][1] - ordered[idx][1]) <= 1e-12:
            end += 1
        avg_zero_rank = 0.5 * (idx + end - 1)
        q_val = 1.0 if n == 1 else (n - 1.0 - avg_zero_rank) / (n - 1.0)
        rrf_val = 1.0 / (rrf_k + avg_zero_rank + 1.0)
        for pos in range(idx, end):
            base_id = ordered[pos][0]
            quantiles[base_id] = q_val
            rrf_scores[base_id] = rrf_val
        idx = end
    return quantiles, rrf_scores


def run_multi_path_recall(
    query: NormalizedTuberQuery,
    bases: list[SeedTuberBaseRecord],
    *,
    path_weights: dict[str, float] | None = None,
    rrf_k: int = 30,
    quantile_blend_alpha: float = 0.55,
    proximity_decay_km: float = 650.0,
    top_k: int = 12,
    path_score_multipliers: dict[str, float] | None = None,
) -> MultiPathRecallResult:
    """Execute three heterogeneous recall paths and fuse via quantile + RRF calibration."""
    weights = path_weights or {
        PATH_AGRONOMIC: 0.42,
        PATH_CLIMATE: 0.34,
        PATH_PROXIMITY: 0.24,
    }
    multipliers = path_score_multipliers or {}

    if not bases:
        return MultiPathRecallResult(
            request_id=query.request_id,
            pool_status=PoolStatus.EMPTY_CANDIDATE_POOL,
            hits=(),
            candidate_count=0,
            active_stock_count=0,
            path_stats={},
        )

    stocked_bases = [b for b in bases if b.available_bags > 0]
    if not stocked_bases:
        return MultiPathRecallResult(
            request_id=query.request_id,
            pool_status=PoolStatus.NO_AVAILABLE_STOCK,
            hits=(),
            candidate_count=len(bases),
            active_stock_count=0,
            path_stats={},
        )

    if query.strict_variety_match:
        q_var = query.variety.strip().lower()
        candidates = [
            b
            for b in stocked_bases
            if q_var == b.variety.strip().lower() or q_var in {a.lower() for a in b.variety_aliases}
        ]
    else:
        candidates = stocked_bases

    if not candidates:
        return MultiPathRecallResult(
            request_id=query.request_id,
            pool_status=PoolStatus.ZERO_MATCH_RECALL,
            hits=(),
            candidate_count=len(bases),
            active_stock_count=len(stocked_bases),
            path_stats={},
        )

    inv_index = AgronomicInvertedIndex(candidates)
    raw_by_path: dict[str, list[tuple[str, float]]] = {
        PATH_AGRONOMIC: [],
        PATH_CLIMATE: [],
        PATH_PROXIMITY: [],
    }
    distances: dict[str, float] = {}
    agronomic_positive_hits = 0

    for base in candidates:
        s_agro = inv_index.score_base(query, base)
        if s_agro > 0.0:
            agronomic_positive_hits += 1
        s_agro *= float(multipliers.get(PATH_AGRONOMIC, 1.0))

        b_vec = base_climate_vector(base)
        s_clim = cosine_similarity(query.climate_vector, b_vec)
        if base.cold_tolerance_c <= query.cold_tolerance_min_c:
            s_clim += 0.12
        s_clim *= float(multipliers.get(PATH_CLIMATE, 1.0))

        dist_km = haversine_km(query.latitude, query.longitude, base.latitude, base.longitude)
        distances[base.base_id] = dist_km
        freshness = 1.0 if 0.5 <= base.cellar_temp_c <= 4.0 else 0.75
        s_prox = math.exp(-dist_km / max(1.0, proximity_decay_km)) * freshness * base.historical_fulfill_rate
        s_prox *= float(multipliers.get(PATH_PROXIMITY, 1.0))

        raw_by_path[PATH_AGRONOMIC].append((base.base_id, s_agro))
        raw_by_path[PATH_CLIMATE].append((base.base_id, s_clim))
        raw_by_path[PATH_PROXIMITY].append((base.base_id, s_prox))

    if agronomic_positive_hits == 0 and query.strict_variety_match:
        return MultiPathRecallResult(
            request_id=query.request_id,
            pool_status=PoolStatus.ZERO_MATCH_RECALL,
            hits=(),
            candidate_count=len(bases),
            active_stock_count=len(stocked_bases),
            path_stats={},
        )

    quantiles_map: dict[str, dict[str, float]] = {}
    rrf_map: dict[str, dict[str, float]] = {}
    z_map: dict[str, dict[str, float]] = {}
    path_stats: dict[str, dict[str, float]] = {}

    for pname, pairs in raw_by_path.items():
        q_dict, r_dict = compute_quantile_and_rrf(pairs, rrf_k=rrf_k)
        quantiles_map[pname] = q_dict
        rrf_map[pname] = r_dict
        mean, std = welford_mean_std(score for _, score in pairs)
        z_map[pname] = {bid: (score - mean) / std for bid, score in pairs}
        path_stats[pname] = {"mean": round(mean, 6), "std": round(std, 6), "count": float(len(pairs))}

    total_w = sum(weights.values()) or 1.0
    max_rrf = 1.0 / (rrf_k + 1.0)
    raw_lookup = {pname: dict(pairs) for pname, pairs in raw_by_path.items()}

    fused_items: list[tuple[float, SeedTuberBaseRecord]] = []
    for base in candidates:
        bid = base.base_id
        q_blend = sum(weights.get(p, 0.0) * quantiles_map[p][bid] for p in raw_by_path) / total_w
        r_blend = sum(weights.get(p, 0.0) * (rrf_map[p][bid] / max_rrf) for p in raw_by_path) / total_w
        fused = quantile_blend_alpha * q_blend + (1.0 - quantile_blend_alpha) * r_blend
        fused_items.append((fused, base))

    fused_items.sort(key=lambda item: (-item[0], item[1].base_id))
    selected = fused_items[: max(1, top_k)]

    hits = tuple(
        BaseCandidateHit(
            base=base,
            raw_path_scores={p: raw_lookup[p][base.base_id] for p in raw_by_path},
            quantile_scores={p: quantiles_map[p][base.base_id] for p in raw_by_path},
            rrf_scores={p: rrf_map[p][base.base_id] for p in raw_by_path},
            z_scores={p: z_map[p][base.base_id] for p in raw_by_path},
            fused_score=score,
            fused_rank=rank,
            distance_km=distances[base.base_id],
        )
        for rank, (score, base) in enumerate(selected, start=1)
    )

    return MultiPathRecallResult(
        request_id=query.request_id,
        pool_status=PoolStatus.OK,
        hits=hits,
        candidate_count=len(bases),
        active_stock_count=len(stocked_bases),
        path_stats=path_stats,
    )


def evaluate_recall_metrics(
    hits: Iterable[BaseCandidateHit],
    relevant_base_ids: set[str],
    *,
    k: int = 10,
) -> RecallEvaluationSummary:
    """Compute NDCG@K, MRR, and Recall@K safely without 0/0 crashes on empty sets."""
    hit_list = list(hits)[: max(1, k)]
    if not relevant_base_ids:
        return RecallEvaluationSummary(
            ndcg_at_k=0.0,
            mrr=0.0,
            recall_at_k=0.0,
            empty_positive_queries=1,
            evaluated_k=k,
        )
    if not hit_list:
        return RecallEvaluationSummary(
            ndcg_at_k=0.0,
            mrr=0.0,
            recall_at_k=0.0,
            empty_positive_queries=0,
            evaluated_k=k,
        )

    dcg = 0.0
    mrr = 0.0
    matched = 0
    for idx, hit in enumerate(hit_list, start=1):
        if hit.base.base_id in relevant_base_ids:
            matched += 1
            dcg += 1.0 / math.log2(idx + 1.0)
            if mrr == 0.0:
                mrr = 1.0 / idx

    ideal_hits = min(len(relevant_base_ids), len(hit_list))
    idcg = sum(1.0 / math.log2(i + 1.0) for i in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    recall = matched / len(relevant_base_ids)
    return RecallEvaluationSummary(
        ndcg_at_k=ndcg,
        mrr=mrr,
        recall_at_k=recall,
        empty_positive_queries=0,
        evaluated_k=k,
    )
