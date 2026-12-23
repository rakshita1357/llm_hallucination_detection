"""Multi-model verification helper wrapping `call2_verify`."""

from __future__ import annotations

import copy
from typing import Dict, List

from Backend.modules.call2_verification import call2_verify


def verify_claims_multi_models(
    claims: List[Dict],
    models: List[str] | None = None,
) -> Dict[str, List[Dict]]:
    """Verify *claims* with one or more verification back-ends."""
    if models is None:
        models = ["gemini"]

    results: Dict[str, List[Dict]] = {}
    for model_name in models:
        claims_copy = copy.deepcopy(claims)
        try:
            enriched = call2_verify(
                claims_copy,
                verification_model=model_name,
            )
            results[model_name] = [
                {
                    "id": c.get("id"),
                    "verdict": c.get("verdict", "insufficient_evidence"),
                }
                for c in enriched
            ]
        except Exception as exc:  # pragma: no cover
            print(f"Verification with model '{model_name}' failed: {exc}")
            results[model_name] = []
    return results


if __name__ == "__main__":  # pragma: no cover
    import json
    import sys

    if len(sys.argv) < 2:
        print("Usage: python -m Backend.modules.multi_model_verification <claims_json_file>")
        sys.exit(1)
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        input_claims = json.load(f)
    out = verify_claims_multi_models(input_claims)
    print(json.dumps(out, indent=2, ensure_ascii=False))
