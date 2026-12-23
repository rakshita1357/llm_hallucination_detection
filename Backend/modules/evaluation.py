"""Evaluation harness for Phase 4 – P4.1 / P4.3.

Runs the full verification pipeline (Call 1 decomposition, concurrent retrieval,
batched verification, local similarity + NLI graph propagation, and aggregation)
on the benchmark dataset and reports:
  - Per-class & macro precision, recall, and F1 against human annotations
  - Cost & latency summary (LLM calls, retrieval calls, p50/p95 latency)
"""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Dict, List, Optional, Tuple

from Backend.modules import metrics
from Backend.modules.call1_decomposition import call1_run
from Backend.modules.call2_verification import call2_verify
from Backend.modules.claim_pair_similarity import compute_claim_pair_similarities
from Backend.modules.graph_propagation import propagate_claims
from Backend.modules.nim_verification import verify_claims
from Backend.modules.nli_cross_encoder import run_nli_on_claim_pairs
from Backend.modules.retrieval import retrieve_for_claims

_LABEL_TO_VERDICT = {
    "Correct": "supported",
    "Incorrect": "refuted",
    "Unsupported": "insufficient_evidence",
}


def _map_label(label: str) -> str:
    return _LABEL_TO_VERDICT.get(label, "insufficient_evidence")


def _compute_confusion(
    preds: List[str], golds: List[str]
) -> Tuple[Dict[str, int], Dict[str, int], Dict[str, int]]:
    classes = ["supported", "refuted", "insufficient_evidence"]
    tp = {c: 0 for c in classes}
    fp = {c: 0 for c in classes}
    fn = {c: 0 for c in classes}

    for p, g in zip(preds, golds):
        if p == g:
            tp[p] += 1
        else:
            fp[p] += 1
            fn[g] += 1
    return tp, fp, fn


def _precision_recall_f1(
    tp: Dict[str, int], fp: Dict[str, int], fn: Dict[str, int]
) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, float]]:
    precision: Dict[str, float] = {}
    recall: Dict[str, float] = {}
    f1: Dict[str, float] = {}
    for cls in tp:
        p = tp[cls] / (tp[cls] + fp[cls]) if (tp[cls] + fp[cls]) > 0 else 0.0
        r = tp[cls] / (tp[cls] + fn[cls]) if (tp[cls] + fn[cls]) > 0 else 0.0
        f = (2 * p * r) / (p + r) if (p + r) > 0 else 0.0
        precision[cls] = p
        recall[cls] = r
        f1[cls] = f
    return precision, recall, f1


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = int(round((pct / 100.0) * (len(ordered) - 1)))
    return ordered[max(0, min(len(ordered) - 1, idx))]


def evaluate_benchmark(
    dataset_path: str = "data/raw/sample_dataset.json",
    limit: Optional[int] = None,
    use_ensemble: bool = True,
) -> Dict:
    """Run the full pipeline on the benchmark and return accuracy + cost/latency metrics."""
    dataset_file = Path(dataset_path)
    if not dataset_file.is_file():
        raise FileNotFoundError(f"Benchmark dataset not found: {dataset_path}")

    with dataset_file.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if limit is not None:
        data = data[:limit]

    all_preds: List[str] = []
    all_golds: List[str] = []
    latencies: List[float] = []
    total_llm_calls = 0
    total_retrieval_calls = 0

    for entry in data:
        metrics.reset()
        t0 = time.perf_counter()

        decomposition = call1_run(entry.get("query", ""), entry.get("llm_response", ""))
        claims = decomposition.get("claims", [])
        if not claims:
            continue

        claims = retrieve_for_claims(claims)
        claims = verify_claims(claims) if use_ensemble else call2_verify(claims)

        # Local Phase-2 graph edges
        edges: List[Dict] = []
        if len(claims) >= 2:
            similar_pairs = compute_claim_pair_similarities(claims, similarity_threshold=0.5)
            text_by_id = {c["id"]: c["text"] for c in claims if "id" in c and "text" in c}
            nli_inputs = [
                {
                    "claim1_id": pair["claim1_id"],
                    "claim1_text": text_by_id[pair["claim1_id"]],
                    "claim2_id": pair["claim2_id"],
                    "claim2_text": text_by_id[pair["claim2_id"]],
                }
                for pair in similar_pairs
                if pair["claim1_id"] in text_by_id and pair["claim2_id"] in text_by_id
            ]
            for res in run_nli_on_claim_pairs(nli_inputs):
                if res["nli"] == "supports":
                    edges.append({"source_id": res["claim1_id"], "target_id": res["claim2_id"], "type": "depends_on"})
                elif res["nli"] == "contradicts":
                    edges.append({"source_id": res["claim1_id"], "target_id": res["claim2_id"], "type": "contradicts"})

        claims = propagate_claims(claims, edges=edges)

        latencies.append(time.perf_counter() - t0)
        total_llm_calls += metrics.llm_calls
        total_retrieval_calls += metrics.retrieval_calls

        gold_labels = entry.get("claim_labels", [])
        gold_verdicts = [_map_label(lbl) for lbl in gold_labels]
        pred_verdicts = [c.get("verdict", "insufficient_evidence") for c in claims]

        length = min(len(pred_verdicts), len(gold_verdicts))
        all_preds.extend(pred_verdicts[:length])
        all_golds.extend(gold_verdicts[:length])

    tp, fp, fn = _compute_confusion(all_preds, all_golds)
    precision, recall, f1 = _precision_recall_f1(tp, fp, fn)

    macro_precision = sum(precision.values()) / len(precision)
    macro_recall = sum(recall.values()) / len(recall)
    macro_f1 = sum(f1.values()) / len(f1)

    return {
        "per_class": {
            cls: {"precision": precision[cls], "recall": recall[cls], "f1": f1[cls]}
            for cls in precision
        },
        "macro": {
            "precision": macro_precision,
            "recall": macro_recall,
            "f1": macro_f1,
        },
        "counts": {"tp": tp, "fp": fp, "fn": fn},
        "performance": {
            "examples_evaluated": len(latencies),
            "avg_latency_s": round(sum(latencies) / max(1, len(latencies)), 3),
            "p50_latency_s": round(_percentile(latencies, 50), 3),
            "p95_latency_s": round(_percentile(latencies, 95), 3),
            "total_llm_calls": total_llm_calls,
            "total_retrieval_calls": total_retrieval_calls,
        },
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run Phase 4 benchmark evaluation.")
    parser.add_argument("--dataset", default="data/raw/sample_dataset.json")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--single-verifier", action="store_true")
    args = parser.parse_args()

    result = evaluate_benchmark(
        dataset_path=args.dataset,
        limit=args.limit,
        use_ensemble=not args.single_verifier,
    )
    print("=== Phase 4 Evaluation (P4.1 / P4.3) ===")
    for cls, vals in result["per_class"].items():
        print(
            f"{cls:23}: precision={vals['precision']:.3f}, "
            f"recall={vals['recall']:.3f}, f1={vals['f1']:.3f}"
        )
    macro = result["macro"]
    print("--- Macro averages ---")
    print(
        f"precision={macro['precision']:.3f}, "
        f"recall={macro['recall']:.3f}, f1={macro['f1']:.3f}"
    )
    print("--- Performance ---")
    print(json.dumps(result["performance"], indent=2))
