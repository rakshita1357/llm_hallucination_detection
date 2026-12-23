"""Thread-safe metrics tracking for Phase 4 P4.3.

Tracks:
* Number of LLM calls (Call 1 and Call 2)
* Number of retrieval queries performed
* Total LLM latency (seconds) and escalated claims count
* Estimated cost based on per-call price
* In-memory run history for the observability dashboard
"""

import threading
from typing import Dict, List

_lock = threading.Lock()

llm_calls: int = 0
retrieval_calls: int = 0
total_latency: float = 0.0
escalated_claims: int = 0

COST_PER_LLM_CALL_USD: float = 0.0001
COST_PER_RETRIEVAL_USD: float = 0.0

_history: List[Dict] = []


def reset() -> None:
    """Reset all per-request counters to zero."""
    global llm_calls, retrieval_calls, total_latency, escalated_claims
    with _lock:
        llm_calls = 0
        retrieval_calls = 0
        total_latency = 0.0
        escalated_claims = 0


def increment_llm_calls() -> None:
    global llm_calls
    with _lock:
        llm_calls += 1


def increment_retrieval_calls() -> None:
    global retrieval_calls
    with _lock:
        retrieval_calls += 1


def increment_escalated_claims(num: int = 1) -> None:
    global escalated_claims
    with _lock:
        escalated_claims += num


def estimate_cost() -> float:
    with _lock:
        return llm_calls * COST_PER_LLM_CALL_USD + retrieval_calls * COST_PER_RETRIEVAL_USD


def add_latency(seconds: float) -> None:
    global total_latency
    with _lock:
        total_latency += seconds


def get_total_latency() -> float:
    with _lock:
        return total_latency


def record_history(entry: Dict) -> None:
    with _lock:
        _history.append(entry)


def get_history() -> List[Dict]:
    with _lock:
        return list(_history)
