"""Residual-claim escalation (Phase 3 – P3.2).

Escalates borderline residual claims identified by ``identify_residual_claims``
with a 15% cap warning. Uses hedging-cue heuristics as a fast offline fallback
without falsely flagging true negative statements (e.g. "X did not happen").
"""

from __future__ import annotations

from typing import Dict, List

# Hedging / speculation cues (deliberately excludes factual negations like "not"/"never")
_UNCERTAIN_CUES = {
    "maybe",
    "perhaps",
    "possibly",
    "possible",
    "might",
    "could",
    "unlikely",
    "allegedly",
    "rumored",
}


def _heuristic_escalation(claim: Dict) -> str:
    """Return ``"refuted"`` if the claim uses speculative hedging cues, else ``"supported"``."""
    text = claim.get("text", "").lower()
    tokens = set(text.split())
    if tokens & _UNCERTAIN_CUES:
        return "refuted"
    return "supported"


def escalate_residual_claims(
    all_claims: List[Dict],
    residual_claims: List[Dict],
    max_fraction: float = 0.15,
) -> List[Dict]:
    """Escalate residual claims while monitoring the 15% cap."""
    if not residual_claims:
        return []
    total = len(all_claims)
    if total > 0 and len(residual_claims) / total > max_fraction:
        print(
            f"[Escalation warning] Residual set size {len(residual_claims)}/{total} "
            f"exceeds {max_fraction * 100:.0f}% – consider reviewing the cap."
        )
    escalated: List[Dict] = []
    for rc in residual_claims:
        verdict = _heuristic_escalation(rc)
        escalated.append({"id": rc.get("id"), "escalated_verdict": verdict})
    return escalated
