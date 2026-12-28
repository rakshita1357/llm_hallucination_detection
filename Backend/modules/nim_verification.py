"""Parallel multi-model verification of claims (NVIDIA NIM + Google Gemini).

Runs a fast, active, cross-lab 3-model ensemble concurrently and aggregates
per-claim verdicts via majority voting:
    - nvidia/nemotron-3.5-lightning-30b-a3b  (NVIDIA NIM, ~1.6s, thinking disabled)
    - nvidia/nemotron-3.5-super-vl-120b-a12b (NVIDIA NIM, ~2.9s, thinking disabled)
    - gemini:gemini-3.5-flash-lite           (Google Gemini, ~2.3s, distinct lab)

Key improvements:
1. Replaced discontinued 410-Gone models (`google/gemma-4-31b-it` and
   `nvidia/nemotron-3-super-120b-a12b`) with live, verified endpoints.
2. Disabled internal thinking tokens (`enable_thinking=False`) on NIM reasoning
   models so they never return empty content or waste 10-15s reasoning.
3. Executes all verifier models concurrently via ThreadPoolExecutor (~3x faster).
4. Respects Call 1's retrieval triage: high-confidence claims marked
   `needs_retrieval=False` with no retrieved evidence bypass Call 2 rather than
   being sent with `Evidence: (none)` and forced to `insufficient_evidence`.
5. Captures concise per-claim `reason` strings from verifiers for the UI.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import time
from typing import Dict, List, Optional, Tuple

from Backend.modules import metrics
from Backend.modules.call2_verification import _SYSTEM_PROMPT, _format_claim_batch
from Backend.modules.genai_client import generate as genai_generate

NVIDIA_NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"

# Live, verified, low-latency cross-lab ensemble (2 NVIDIA NIM + 1 Google Gemini)
VERIFICATION_MODEL_IDS = [
    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "gemini:gemini-3.5-flash-lite",
]

# Fallback Gemini verifier on the same GOOGLE_API_KEY if primary hits transient 503/overload
_GEMINI_VERIFY_FALLBACK_MODEL = "gemini-2.5-flash"

_VALID_VERDICTS = {"supported", "refuted", "insufficient_evidence"}


def _get_nim_api_key() -> Optional[str]:
    """Read the dedicated NVIDIA NIM verification key (falling back to primary key)."""
    return os.getenv("NVIDIA_NIM_API_2") or os.getenv("NVIDIA_NIM_API")


def call_nim_model(
    model_id: str, system_prompt: str, user_prompt: str
) -> Optional[str]:
    """Invoke a configured verification model (NVIDIA NIM or ``gemini:<model>``).

    Returns the raw response text, or None on failure.
    """
    start = time.perf_counter()

    # Cross-lab Google Gemini verifier path
    if model_id.startswith("gemini:"):
        gemini_model = model_id.split(":", 1)[1]
        models_to_try = [gemini_model]
        if gemini_model != _GEMINI_VERIFY_FALLBACK_MODEL:
            models_to_try.append(_GEMINI_VERIFY_FALLBACK_MODEL)

        for idx, candidate_model in enumerate(models_to_try):
            try:
                resp = genai_generate(
                    model=candidate_model,
                    prompt=system_prompt + "\n\n" + user_prompt,
                    temperature=0.0,
                    max_output_tokens=2048,
                    thinking_budget=0,
                )
                if resp is None:
                    metrics.add_latency(time.perf_counter() - start)
                    return None
                content = (resp.text or "").strip()
                if not content:
                    print(
                        f"[VERIFY FAILED] model='gemini:{candidate_model}' returned empty content"
                    )
                    if idx + 1 < len(models_to_try):
                        print(
                            f"[VERIFY FALLBACK] switching Gemini verifier to 'gemini:{models_to_try[idx + 1]}'"
                        )
                        continue
                    metrics.add_latency(time.perf_counter() - start)
                    return None
                metrics.add_latency(time.perf_counter() - start)
                return content
            except Exception as e:
                print(f"[VERIFY FAILED] model='gemini:{candidate_model}' exception={e!r}")
                if idx + 1 < len(models_to_try):
                    print(
                        f"[VERIFY FALLBACK] switching Gemini verifier to 'gemini:{models_to_try[idx + 1]}'"
                    )
                    continue
                metrics.add_latency(time.perf_counter() - start)
                return None

    # NVIDIA NIM OpenAI-compatible verifier path
    api_key = _get_nim_api_key()
    if not api_key:
        print("[NIM VERIFY SKIPPED] NVIDIA_NIM_API_2 not configured")
        return None

    try:
        from openai import OpenAI
    except Exception as e:
        print(f"[NIM VERIFY FAILED] openai package not available: {e!r}")
        return None

    try:
        client = OpenAI(
            api_key=api_key,
            base_url=NVIDIA_NIM_BASE_URL,
            timeout=20.0,
            max_retries=0,
        )
        response = client.chat.completions.create(
            model=model_id,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
            max_tokens=1500,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
        metrics.add_latency(time.perf_counter() - start)
        content = response.choices[0].message.content
        if not content or not content.strip():
            print(f"[NIM VERIFY FAILED] model={model_id!r} returned empty content")
            return None
        return content
    except Exception as e:
        metrics.add_latency(time.perf_counter() - start)
        print(f"[NIM VERIFY FAILED] model={model_id!r} exception={e!r}")
        return None


def _parse_verdicts(response_text: str, model_id: str = "") -> List[Dict]:
    """Extract the ``verdicts`` list from the model's raw response."""
    if not response_text:
        return []
    cleaned = response_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
        cleaned = re.sub(r"```\s*$", "", cleaned)
        cleaned = cleaned.strip()
    json_match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    json_str = json_match.group(0) if json_match else cleaned
    try:
        data = json.loads(json_str)
        if isinstance(data, dict) and isinstance(data.get("verdicts"), list):
            return data["verdicts"]
        print(
            f"[NIM VERIFY] model={model_id!r} unexpected JSON shape (no 'verdicts' key): {json_str[:250]!r}"
        )
    except Exception as e:
        print(
            f"[NIM VERIFY] model={model_id!r} JSON parse failed: {e!r} | raw: {json_str[:250]!r}"
        )
    return []


def verify_claims(
    claims: List[Dict], model_ids: Optional[List[str]] = None
) -> List[Dict]:
    """Verify claims concurrently across the configured multi-model ensemble.

    Claims explicitly triaged by Call 1 as high-confidence / not needing
    retrieval (`needs_retrieval is False`, `self_confidence >= 0.7`, and no
    evidence attached) bypass Call 2 per the bounded-cost architecture so they
    are not falsely penalized for having empty evidence. All other claims are
    verified in parallel batches and combined via majority voting.
    """
    if not claims:
        return []

    if model_ids is None:
        model_ids = VERIFICATION_MODEL_IDS

    claims_to_verify: List[Dict] = []
    skipped_ids = set()

    for claim in claims:
        has_evidence = bool(claim.get("evidence"))
        needs_ret = claim.get("needs_retrieval", True)
        self_conf = claim.get("self_confidence")
        high_conf = isinstance(self_conf, (int, float)) and float(self_conf) >= 0.7

        if not needs_ret and not has_evidence and high_conf:
            skipped_ids.add(claim.get("id"))
            claim["verdict"] = "supported"
            claim["verification_path"] = "high_confidence_skip"
            claim["_verifier_results"] = ["supported"]
            claim["reason"] = (
                "High-confidence contextual/general claim; external retrieval was not required."
            )
        else:
            claims_to_verify.append(claim)

    batch_size = 20
    tasks: List[Tuple[str, List[Dict]]] = []
    for model_id in model_ids:
        for i in range(0, len(claims_to_verify), batch_size):
            tasks.append((model_id, claims_to_verify[i : i + batch_size]))

    def _run_task(task: Tuple[str, List[Dict]]) -> List[Dict]:
        m_id, batch = task
        user_prompt = _format_claim_batch(batch)
        metrics.increment_llm_calls()
        resp_text = call_nim_model(m_id, _SYSTEM_PROMPT, user_prompt)
        if resp_text is None:
            return []
        return _parse_verdicts(resp_text, m_id)

    verdicts_by_claim: Dict[str, List[str]] = defaultdict(list)
    reasons_by_claim_verdict: Dict[Tuple[str, str], List[str]] = defaultdict(list)

    if len(tasks) == 1:
        task_outputs = [_run_task(tasks[0])]
    elif len(tasks) > 1:
        max_workers = min(len(tasks), 6)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            task_outputs = list(pool.map(_run_task, tasks))
    else:
        task_outputs = []

    for batch_verdicts in task_outputs:
        for v in batch_verdicts:
            if not isinstance(v, dict):
                continue
            claim_id = v.get("id")
            verdict = str(v.get("verdict", "")).strip().lower()
            reason = str(v.get("reason") or v.get("explanation") or "").strip()
            if claim_id and verdict in _VALID_VERDICTS:
                verdicts_by_claim[claim_id].append(verdict)
                if reason:
                    reasons_by_claim_verdict[(claim_id, verdict)].append(reason)

    for claim in claims:
        cid = claim.get("id")
        if cid in skipped_ids:
            continue
        vlist = verdicts_by_claim.get(cid, [])
        claim["_verifier_results"] = vlist
        claim["verification_path"] = "multi_model_ensemble"
        if not vlist:
            claim["verdict"] = "insufficient_evidence"
            claim["reason"] = (
                "No verification models returned a verdict for this claim."
                if claim.get("evidence")
                else "No external evidence was retrieved to verify this claim."
            )
            continue

        counts = Counter(vlist)
        most_common = counts.most_common()
        top_count = most_common[0][1]
        top_verdicts = [v for v, c in most_common if c == top_count]
        if len(top_verdicts) == 1:
            winning_verdict = top_verdicts[0]
            claim["verdict"] = winning_verdict
            reasons = reasons_by_claim_verdict.get((cid, winning_verdict), [])
            if reasons:
                claim["reason"] = reasons[0]
            elif winning_verdict == "insufficient_evidence":
                claim["reason"] = (
                    "Retrieved evidence did not conclusively confirm or refute this claim."
                )
            elif winning_verdict == "refuted":
                claim["reason"] = "Retrieved evidence directly contradicts this claim."
            else:
                claim["reason"] = "Supported by retrieved evidence."
        else:
            claim["verdict"] = "insufficient_evidence"
            claim["reason"] = (
                f"Verification models disagreed ({', '.join(vlist)}); marked unverified."
            )
    return claims


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python -m Backend.modules.nim_verification <claims_json_file>")
        sys.exit(1)
    path = sys.argv[1]
    with open(path, "r", encoding="utf-8") as f:
        input_claims = json.load(f)
    results = verify_claims(input_claims)
    print(json.dumps(results, indent=2))
