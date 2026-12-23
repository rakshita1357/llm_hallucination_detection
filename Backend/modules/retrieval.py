"""Evidence retrieval for flagged claims (Phase 1 -> P1.3).

Queries the Exa Search API concurrently across all unique claim queries using
a thread pool and caches results per process so repeated queries do not incur
extra network calls.

Public API:
* ``deduplicate_queries`` – deduplicates query strings while preserving order.
* ``retrieve_for_claims`` – enriches each claim with an ``evidence`` field
  (list of ``{"snippet": ..., "source": ..., "title": ...}``).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import threading
from typing import Dict, List

import requests

from Backend.modules import metrics

# Process-level per-session evidence cache (thread-safe)
_EVIDENCE_CACHE: Dict[str, List[Dict[str, str]]] = {}
_CACHE_LOCK = threading.Lock()


def _search(query: str, top_k: int = 3) -> List[Dict[str, str]]:
    """Search the web for *query* using the Exa API and return up to *top_k* results.

    Each result is a dictionary with ``snippet``, ``source`` (URL), and ``title``.
    If EXA_API_KEY is missing or the request fails, an empty list is returned.
    """
    if not query:
        return []
    api_key = os.getenv("EXA_API_KEY")
    if not api_key:
        return []
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "query": query,
        "type": "auto",
        "num_results": top_k,
        "contents": {
            "highlights": {"numSentences": 3, "highlightsPerUrl": 1, "query": query},
            "text": {"maxCharacters": 500},
        },
    }
    try:
        resp = requests.post(
            "https://api.exa.ai/search", json=payload, headers=headers, timeout=8
        )
        resp.raise_for_status()
        data = resp.json()
        results: List[Dict[str, str]] = []
        for item in data.get("results", [])[:top_k]:
            snippet = ""
            contents = item.get("contents")
            if isinstance(contents, dict):
                highlights = contents.get("highlights")
            else:
                highlights = item.get("highlights")
            if isinstance(highlights, list) and highlights:
                snippet = " ".join(str(h) for h in highlights if h)
            elif isinstance(highlights, str):
                snippet = highlights
            if not snippet:
                text = (
                    contents.get("text")
                    if isinstance(contents, dict)
                    else item.get("text")
                )
                if isinstance(text, str):
                    snippet = text
            results.append(
                {
                    "snippet": snippet,
                    "source": item.get("url", ""),
                    "title": item.get("title", ""),
                }
            )
        return results
    except Exception as e:
        print(f"[EXA SEARCH FAILED] query={query[:60]!r} err={e!r}")
        return []


def _get_evidence(query: str) -> List[Dict[str, str]]:
    """Return cached evidence if present, otherwise perform a search."""
    with _CACHE_LOCK:
        cached = _EVIDENCE_CACHE.get(query)
    if cached is not None:
        return cached
    results = _search(query)
    with _CACHE_LOCK:
        _EVIDENCE_CACHE[query] = results
    return results


def deduplicate_queries(queries: List[str]) -> List[str]:
    """Deduplicate a list of search queries whilst preserving order."""
    seen = set()
    deduped: List[str] = []
    for q in queries:
        if q not in seen:
            seen.add(q)
            deduped.append(q)
    return deduped


def retrieve_for_claims(claims: List[Dict]) -> List[Dict]:
    """Enrich claims with evidence concurrently when ``needs_retrieval`` is true.

    Each claim requiring retrieval must contain a ``search_query`` string.
    Returns a new list of claim dictionaries where the ``evidence`` key holds
    a list of snippet dictionaries (or an empty list when no retrieval is needed).
    """
    queries = [
        c["search_query"]
        for c in claims
        if c.get("needs_retrieval") and c.get("search_query")
    ]
    unique_queries = deduplicate_queries(queries)

    if unique_queries:
        # Fetch uncached queries concurrently for low latency
        uncached: List[str] = []
        with _CACHE_LOCK:
            for q in unique_queries:
                if q not in _EVIDENCE_CACHE:
                    uncached.append(q)

        if len(uncached) == 1:
            _get_evidence(uncached[0])
        elif len(uncached) > 1:
            max_workers = min(8, len(uncached))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                list(pool.map(_get_evidence, uncached))

        for _ in unique_queries:
            metrics.increment_retrieval_calls()

    enriched_claims: List[Dict] = []
    with _CACHE_LOCK:
        for claim in claims:
            if claim.get("needs_retrieval") and claim.get("search_query"):
                evidence = _EVIDENCE_CACHE.get(claim["search_query"], [])
            else:
                evidence = []
            new_claim = dict(claim)
            new_claim["evidence"] = list(evidence)
            enriched_claims.append(new_claim)
    return enriched_claims
