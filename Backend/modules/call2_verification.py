"""Call 2 – Batched verification of claims.

Provides shared verification prompts/formatting and a Gemini-backed batched
verifier (`call2_verify`). The primary production pipeline uses
`Backend.modules.nim_verification.verify_claims`, which runs a parallel
multi-model ensemble (NVIDIA NIM + Google Gemini) sharing these prompts.
"""

from __future__ import annotations

import json
import re
from typing import Dict, List

from Backend.modules import metrics
from Backend.modules.genai_client import generate as genai_generate, get_client as genai_get_client

GEMINI_MODEL_NAME = "gemini-2.5-flash"


def _get_llm_client(model_name: str):
    """Return a truthy marker if the given model name is usable, else None."""
    model_name = model_name.lower()
    if model_name == "gemini":
        return genai_get_client()
    return None


# ---------------------------------------------------------------------------
# Prompt construction helpers (shared with nim_verification)
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """You are a precise factual claim verifier. Verify each claim against the provided evidence snippets.
Output ONLY a valid JSON object matching this exact schema (no markdown fences or commentary outside JSON):

{"verdicts": [{"id": "<claim_id>", "verdict": "<supported|refuted|insufficient_evidence>", "reason": "<concise 1-sentence justification>"}]}

Rules:
1. Rely ONLY on the evidence supplied for each claim — do not invent external sources.
2. Output "supported" if the evidence confirms the claim's core factual meaning (including equivalent ranges, paraphrases, or confirming a claimed hoax/non-existence).
3. Output "refuted" if the evidence directly contradicts the claim (wrong numbers, entities, dates, or assertions).
4. Output "insufficient_evidence" if the evidence is empty, off-topic, or does not address the claim.
5. Every claim ID in the input MUST appear exactly once in "verdicts" with a concise 1-sentence "reason".
"""


def _format_claim_batch(claims: List[Dict]) -> str:
    """Create a user-prompt string describing a batch of claims and their evidence."""
    parts: List[str] = []
    for claim in claims:
        claim_id = claim.get("id", "")
        claim_text = claim.get("text", "")
        evidence = claim.get("evidence", [])
        snippets = [
            e.get("snippet", "").strip()
            for e in evidence
            if isinstance(e, dict) and e.get("snippet", "").strip()
        ]
        evidence_block = "\n".join(f"- {s}" for s in snippets) if snippets else "(none)"
        parts.append(
            f"ID: {claim_id}\nClaim: {claim_text}\nEvidence:\n{evidence_block}\n"
        )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Core Gemini verification logic
# ---------------------------------------------------------------------------

def _verify_batch(claims_batch: List[Dict], verification_model: str = "gemini") -> List[Dict]:
    """Verify a single batch of up to 20 claims using Gemini."""
    client = _get_llm_client(verification_model)
    if client is None:
        return [
            {
                "id": c.get("id", ""),
                "verdict": "insufficient_evidence",
                "reason": "Verification model unavailable.",
            }
            for c in claims_batch
        ]

    user_prompt = _format_claim_batch(claims_batch)
    attempt = 0
    while attempt < 2:
        metrics.increment_llm_calls()
        try:
            response = genai_generate(
                model=GEMINI_MODEL_NAME,
                prompt=_SYSTEM_PROMPT + "\n\n" + user_prompt,
                temperature=0.0,
                max_output_tokens=2048,
                thinking_budget=0,
            )
            content = (response.text if response is not None else "") or ""

            cleaned = content.strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
                cleaned = re.sub(r"```\s*$", "", cleaned)
                cleaned = cleaned.strip()

            json_match = re.search(r"\{.*\}", cleaned, re.DOTALL)
            json_str = json_match.group(0) if json_match else cleaned
            data = json.loads(json_str)
            if isinstance(data, dict) and "verdicts" in data and isinstance(data["verdicts"], list):
                return data["verdicts"]
            print(f"Call2: malformed output on attempt {attempt + 1}, retrying...")
        except Exception as e:
            print(f"[CALL2 VERIFY FAILED] attempt {attempt + 1}: {e!r}")
        attempt += 1

    fallback = []
    for c in claims_batch:
        conf = c.get("self_confidence")
        if isinstance(conf, (int, float)):
            if conf >= 0.8:
                verdict = "supported"
            elif conf <= 0.2:
                verdict = "refuted"
            else:
                verdict = "insufficient_evidence"
        else:
            verdict = "insufficient_evidence"
        fallback.append({"id": c.get("id", ""), "verdict": verdict, "reason": ""})
    return fallback


def call2_verify(
    claims: List[Dict], batch_size: int = 20, verification_model: str = "gemini"
) -> List[Dict]:
    """Verify all claims in batches of up to *batch_size*."""
    if not claims:
        return []

    enriched: List[Dict] = []
    for i in range(0, len(claims), batch_size):
        batch = claims[i : i + batch_size]
        verdicts = _verify_batch(batch, verification_model)
        verdict_map = {
            v.get("id", ""): (
                v.get("verdict", "insufficient_evidence"),
                v.get("reason", v.get("explanation", "")),
            )
            for v in verdicts
            if isinstance(v, dict)
        }
        for claim in batch:
            claim_copy = dict(claim)
            verdict, reason = verdict_map.get(
                claim.get("id", ""), ("insufficient_evidence", "")
            )
            claim_copy["verdict"] = verdict
            if reason:
                claim_copy["reason"] = reason
            enriched.append(claim_copy)
    return enriched


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python -m Backend.modules.call2_verification <claims_json_file>")
        sys.exit(1)
    path = sys.argv[1]
    with open(path, "r", encoding="utf-8") as f:
        input_claims = json.load(f)
    results = call2_verify(input_claims)
    print(json.dumps(results, indent=2))
