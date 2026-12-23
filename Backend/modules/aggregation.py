"""Evidence-weighted aggregation of claim verification results.

Combines per-claim verification verdicts, evidence quality, verifier agreement,
and Phase-2 graph adjustments (dependency down-weighting and internal
consistency failures) into an aggregate confidence score in [0, 1].
"""

from __future__ import annotations

from collections import Counter
from typing import Dict, List
from urllib.parse import urlparse

_VERDICT_BASE_SCORE = {
    "supported": 1.0,
    "refuted": 0.0,
    "insufficient_evidence": 0.1,
}

_MIN_CLAIM_SCORE = 0.05


def _base_score_from_verdict(verdict: str) -> float:
    return _VERDICT_BASE_SCORE.get(verdict, _MIN_CLAIM_SCORE)


def _evidence_quality_score(claim: Dict) -> float:
    """Calculate evidence quality score in [0, 1] based on retrieved evidence."""
    evidence = claim.get("evidence", [])
    if not evidence:
        return 0.0

    sources = set()
    total_snippet_length = 0
    for ev in evidence:
        if isinstance(ev, dict):
            url = ev.get("source", "")
            if url:
                try:
                    domain = urlparse(url).netloc
                    if domain:
                        sources.add(domain)
                except Exception:
                    pass
            snippet = ev.get("snippet", "")
            if isinstance(snippet, str):
                total_snippet_length += len(snippet)

    num_sources = len(evidence)
    num_unique_domains = len(sources)

    source_score = min(num_sources / 5.0, 1.0)
    diversity_score = min(num_unique_domains / 3.0, 1.0) * 0.3
    avg_snippet_len = total_snippet_length / max(num_sources, 1)
    length_score = min(avg_snippet_len / 500.0, 1.0) * 0.2

    return min(source_score + diversity_score + length_score, 1.0)


def _verifier_agreement_score(claim: Dict) -> float:
    """Calculate verifier agreement score in [0, 1]."""
    verifier_results = claim.get("_verifier_results", [])
    if not verifier_results:
        return 0.0

    counts = Counter(verifier_results)
    total = len(verifier_results)
    max_count = max(counts.values())

    agreement = max_count / total if total > 0 else 0.0
    verifier_count_bonus = min(total / 3.0, 1.0) * 0.2
    return min(agreement + verifier_count_bonus, 1.0)


def _compute_claim_score(claim: Dict) -> float:
    """Compute final reliability score in [_MIN_CLAIM_SCORE, 1.0] for one claim."""
    verdict = claim.get("verdict", "insufficient_evidence")
    base_score = _base_score_from_verdict(verdict)
    evidence_quality = _evidence_quality_score(claim)
    agreement = _verifier_agreement_score(claim)

    if verdict == "supported":
        if claim.get("verification_path") == "high_confidence_skip":
            self_conf = claim.get("self_confidence")
            sc = max(0.0, min(1.0, float(self_conf))) if isinstance(self_conf, (int, float)) else 0.85
            score = min(0.95, 0.75 + 0.2 * sc)
        else:
            score = 0.7 * base_score + 0.15 * evidence_quality + 0.15 * agreement
    elif verdict == "refuted":
        # Stronger contradicting evidence & verifier agreement pushes reliability closer to floor
        refutation_strength = 0.5 * evidence_quality + 0.5 * agreement
        score = 0.15 * (1.0 - refutation_strength)
    else:  # insufficient_evidence
        self_conf = claim.get("self_confidence")
        if isinstance(self_conf, (int, float)):
            sc = max(0.0, min(1.0, float(self_conf)))
            self_conf_boost = sc * 0.3
        else:
            self_conf_boost = 0.0
        score = 0.6 * base_score + 0.2 * evidence_quality + 0.2 * self_conf_boost

    # Apply Phase-2 graph adjustments
    if claim.get("graph_downweighted"):
        score *= 0.5
    if claim.get("internal_consistency_failure"):
        score = min(score, 0.2)

    return max(min(score, 1.0), _MIN_CLAIM_SCORE)


def aggregate_claims(claims: List[Dict]) -> Dict:
    """Aggregate per-claim verification results into an evidence-weighted confidence."""
    if not claims:
        return {"aggregate_confidence": 0.0, "report": []}

    report: List[Dict] = []
    total_score = 0.0
    for claim in claims:
        verdict = claim.get("verdict", "insufficient_evidence")
        score = _compute_claim_score(claim)
        total_score += score
        entry = {
            "id": claim.get("id"),
            "text": claim.get("text"),
            "verdict": verdict,
            "score": round(score, 3),
        }
        if claim.get("reason"):
            entry["reason"] = claim["reason"]
        report.append(entry)

    aggregate_confidence = round(total_score / len(claims), 3)
    return {"aggregate_confidence": aggregate_confidence, "report": report}


if __name__ == "__main__":
    import json
    import sys

    if len(sys.argv) < 2:
        print("Usage: python -m Backend.modules.aggregation <claims_json_file>")
        sys.exit(1)
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        claims = json.load(f)
    result = aggregate_claims(claims)
    print(json.dumps(result, indent=2))
