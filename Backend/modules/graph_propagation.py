"""Graph propagation utilities (Phase 2 – P2.3).

Deterministic local propagation step that adjusts claim confidence based on a
directed claim graph without external API calls:

1. **Verdict-aligned base confidence** – initializes ``effective_confidence``
   from the claim's verification verdict (modulated slightly by ``self_confidence``
   within that verdict's band) so unverified or refuted claims never falsely
   report 99% confidence.
2. **Dependency down-weighting** – if claim A is ``refuted`` and claim B has a
   ``depends_on`` edge from A -> B, B's ``effective_confidence`` is halved and
   ``graph_downweighted = True`` is recorded.
3. **Internal inconsistency detection** – for any ``contradicts`` edge between
   two claims where neither has external evidence, both claims are flagged with
   ``internal_consistency_failure = True`` and their confidence is capped.
"""

from __future__ import annotations

from typing import Dict, List

_VERDICT_CONFIDENCE = {
    "supported": 1.0,
    "refuted": 0.0,
    "insufficient_evidence": 0.5,
}


def _initial_effective_confidence(claim: Dict) -> float:
    """Compute a verdict-aware initial confidence in [0, 1]."""
    verdict = claim.get("verdict")
    self_conf = claim.get("self_confidence")
    has_self = isinstance(self_conf, (int, float))
    sc = max(0.0, min(1.0, float(self_conf))) if has_self else None

    if verdict == "supported":
        return round(0.75 + 0.25 * sc, 3) if sc is not None else 1.0
    if verdict == "refuted":
        return 0.0
    if verdict == "insufficient_evidence":
        return round(0.3 + 0.3 * sc, 3) if sc is not None else 0.5
    return round(sc, 3) if sc is not None else _VERDICT_CONFIDENCE.get(verdict, 0.5)


def propagate_claims(claims: List[Dict], edges: List[Dict]) -> List[Dict]:
    """Adjust claim confidences based on a directed edge graph."""
    claim_map: Dict[str, Dict] = {c["id"]: dict(c) for c in claims if "id" in c}

    for claim in claim_map.values():
        claim["effective_confidence"] = _initial_effective_confidence(claim)

    # 1. Dependency down-weighting (refuted -> dependent claim).
    for edge in edges:
        if edge.get("type") != "depends_on":
            continue
        src_id = edge.get("source_id")
        tgt_id = edge.get("target_id")
        if not src_id or not tgt_id:
            continue
        src_claim = claim_map.get(src_id)
        tgt_claim = claim_map.get(tgt_id)
        if src_claim and tgt_claim and src_claim.get("verdict") == "refuted":
            tgt_claim["effective_confidence"] = round(
                tgt_claim["effective_confidence"] * 0.5, 3
            )
            tgt_claim["graph_downweighted"] = True

    # 2. Internal-consistency detection (contradicts without external evidence).
    for edge in edges:
        if edge.get("type") != "contradicts":
            continue
        src_id = edge.get("source_id")
        tgt_id = edge.get("target_id")
        if not src_id or not tgt_id:
            continue
        src_claim = claim_map.get(src_id)
        tgt_claim = claim_map.get(tgt_id)
        if not src_claim or not tgt_claim:
            continue
        src_evidence = src_claim.get("evidence", []) or []
        tgt_evidence = tgt_claim.get("evidence", []) or []
        if not src_evidence and not tgt_evidence:
            for c in (src_claim, tgt_claim):
                c["internal_consistency_failure"] = True
                c["effective_confidence"] = min(c["effective_confidence"], 0.2)
                if not c.get("reason") or "No external evidence" in c.get("reason", ""):
                    c["reason"] = (
                        "Internal contradiction detected with another claim without resolving external evidence."
                    )

    return list(claim_map.values())
