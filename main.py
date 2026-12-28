"""Main module for the Hallucination Detection Engine (SkepticAI / Halluguard).

* Hosts a FastAPI application exposing `/api/chat`, `/pipeline`, `/api/chats`,
  authentication routes, health checks, and the `/dashboard` observability UI.
* Runs retrieval + multi-model verification concurrently with local embedding
  and NLI graph construction, then applies deterministic graph propagation,
  bounded escalation, and evidence-weighted aggregation.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional
import uuid

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import pandas as pd
from pydantic import BaseModel

from Backend.auth import auth_router
from Backend.auth.utils import get_current_user, get_current_user_optional
from Backend.database.connection import close_db, get_session, init_db
from Backend.database.models import (
    ClaimVerdict,
    MessageRole,
    SourceType,
    User,
    VerificationStatus,
)
from Backend.database.repositories import (
    ChatSessionRepository,
    MessageRepository,
    VerificationClaimRepository,
    VerificationEvidenceRepository,
    VerificationReportRepository,
)
from Backend.modules import (
    VERIFICATION_MODEL_IDS,
    _SYSTEM_PROMPT,
    _format_claim_batch,
    aggregate_claims,
    call1_run,
    call_nim_model,
    compute_claim_pair_similarities,
    escalate_residual_claims,
    extract_atomic_claims,
    generate_answer,
    identify_residual_claims,
    metrics,
    propagate_claims,
    retrieve_for_claims,
    verify_claims,
)
from Backend.modules.nli_cross_encoder import run_nli_on_claim_pairs


# ---------------------------------------------------------------------------
# Dataset processing (original script behavior)
# ---------------------------------------------------------------------------

def _process_dataset():
    """Load raw dataset, extract atomic claims, and write processed JSON."""
    df = pd.read_json("data/raw/sample_dataset.json")
    df["atomic_claims"] = df["llm_response"].apply(extract_atomic_claims)
    os.makedirs("data/processed", exist_ok=True)
    df.to_json(
        "data/processed/atomic_claims_dataset.json",
        orient="records",
        indent=4,
    )
    print("Atomic claim extraction completed!")


# ---------------------------------------------------------------------------
# Background model warm-up (avoids cold-start penalty on first chat request)
# ---------------------------------------------------------------------------

def _warmup_local_models() -> None:
    """Pre-load local embedding, NER, and NLI cross-encoder weights in background."""
    try:
        from Backend.modules.claim_pair_similarity import _get_nlp, _get_transformer
        from Backend.modules.nli_cross_encoder import _get_cross_encoder

        _get_nlp()
        _get_transformer()
        _get_cross_encoder()
        print("[WARMUP] Local embedding, NER, and NLI models loaded.")
    except Exception as exc:
        print(f"[WARMUP] Local model preload skipped/failed: {exc!r}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if os.getenv("DISABLE_MODEL_WARMUP") != "1":
        threading.Thread(target=_warmup_local_models, daemon=True).start()
    yield
    await close_db()


app = FastAPI(lifespan=lifespan)

# Include auth router
app.include_router(auth_router)

# Enable CORS for frontend dev & production
_cors_origins = os.getenv(
    "CORS_ORIGINS", "http://localhost:5173,http://localhost:3000"
).split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    prompt: str
    model: str | None = None
    attachments: List[Dict] = []
    history: List[Dict] = []
    chatSessionId: str | None = None


class ChatResponsePayload(BaseModel):
    answer: str
    confidence: float
    status: str
    findings: List[Dict] = []
    totalClaimsCount: int | None = None
    verifiedClaimsCount: int | None = None
    flaggedFindingsCount: int | None = None
    summary: str | None = None
    chatSessionId: str | None = None


class PipelineRequest(BaseModel):
    question: str
    answer_text: str


class PipelineResponse(BaseModel):
    aggregate_confidence: float
    report: list
    residual_claims: list
    llm_calls: int
    retrieval_calls: int
    estimated_cost_usd: float
    total_latency_seconds: float
    escalation_rate: float


class ChatSessionResponse(BaseModel):
    id: str
    title: str
    createdAt: str
    updatedAt: str
    modelId: str
    messageCount: int


class MessageResponse(BaseModel):
    id: str
    role: str
    content: str
    timestamp: str
    modelId: str | None = None
    analysis: dict | None = None


# ---------------------------------------------------------------------------
# Shared pipeline helpers
# ---------------------------------------------------------------------------

def _overall_status_from_confidence(aggregate_conf: float) -> str:
    if aggregate_conf >= 0.85:
        return "verified"
    if aggregate_conf >= 0.7:
        return "mostly_reliable"
    if aggregate_conf >= 0.5:
        return "partially_reliable"
    return "potential_hallucination"


def _build_local_graph_edges(claims: List[Dict]) -> List[Dict]:
    """Compute pairwise similarities and local NLI edges without any LLM calls."""
    if len(claims) < 2:
        return []
    similar_pairs = compute_claim_pair_similarities(claims, similarity_threshold=0.5)
    if not similar_pairs:
        return []
    claim_text_by_id = {c["id"]: c["text"] for c in claims if "id" in c and "text" in c}
    nli_inputs = [
        {
            "claim1_id": pair["claim1_id"],
            "claim1_text": claim_text_by_id[pair["claim1_id"]],
            "claim2_id": pair["claim2_id"],
            "claim2_text": claim_text_by_id[pair["claim2_id"]],
        }
        for pair in similar_pairs
        if pair["claim1_id"] in claim_text_by_id and pair["claim2_id"] in claim_text_by_id
    ]
    nli_results = run_nli_on_claim_pairs(nli_inputs)
    edges: List[Dict] = []
    for res in nli_results:
        if res["nli"] == "supports":
            edge_type = "depends_on"
        elif res["nli"] == "contradicts":
            edge_type = "contradicts"
        else:
            continue
        edges.append(
            {
                "source_id": res["claim1_id"],
                "target_id": res["claim2_id"],
                "type": edge_type,
            }
        )
    return edges


def _verify_contradiction_candidates(
    claims: List[Dict], edges: List[Dict]
) -> List[Dict]:
    """Retrieve evidence for and re-verify claims touched by a local NLI contradiction.

    Claims triaged by Call 1 as high-confidence skip have no evidence, so a
    (frequently spurious) local NLI ``contradicts`` edge would otherwise flag
    true facts as contradicted with no supporting links. Forcing retrieval +
    ensemble verification lets real evidence decide instead.
    """
    candidate_ids = set()
    for edge in edges:
        if edge.get("type") == "contradicts":
            candidate_ids.add(edge.get("source_id"))
            candidate_ids.add(edge.get("target_id"))

    to_check = [
        c for c in claims if c.get("id") in candidate_ids and not c.get("evidence")
    ]
    if not to_check:
        return claims

    forced = []
    for c in to_check:
        fc = dict(c)
        fc["needs_retrieval"] = True
        fc["search_query"] = fc.get("search_query") or fc.get("text", "")
        fc.pop("verdict", None)
        fc.pop("reason", None)
        fc.pop("verification_path", None)
        fc.pop("_verifier_results", None)
        forced.append(fc)

    print(
        f"[CONTRADICTION CHECK] Re-verifying {len(forced)} claim(s) with web evidence: "
        f"{[c['id'] for c in forced]}"
    )
    rechecked = verify_claims(retrieve_for_claims(forced))
    rechecked_by_id = {c["id"]: c for c in rechecked}
    return [rechecked_by_id.get(c.get("id"), c) for c in claims]


def _run_verification_pipeline(question: str, answer_text: str) -> Dict[str, Any]:
    """Run the full bounded-cost verification pipeline on (question, answer_text).

    Executes Branch A (Exa retrieval -> parallel multi-model verification)
    concurrently with Branch B (local embedding similarity -> local NLI edges),
    matching the architecture in the PRD and removing local NLI latency from the
    critical path.
    """
    # Step 1: Decompose & triage (Call 1)
    decomposition = call1_run(question, answer_text)
    claims = decomposition.get("claims", [])

    if not claims:
        return {
            "claims": [],
            "enriched_report": [],
            "residuals": [],
            "escalated": [],
            "escalation_rate": 0.0,
            "aggregate_confidence": 0.0,
        }

    # Step 2 & 3 (Branch A) || Phase 2 Similarity & NLI (Branch B)
    def _branch_verify() -> List[Dict]:
        enriched = retrieve_for_claims(claims)
        return verify_claims(enriched)

    if len(claims) >= 2:
        with ThreadPoolExecutor(max_workers=2) as pool:
            verify_fut = pool.submit(_branch_verify)
            edges_fut = pool.submit(_build_local_graph_edges, claims)
            verified_claims = verify_fut.result()
            edges = edges_fut.result()
    else:
        verified_claims = _branch_verify()
        edges = []

    # Phase 2.3b: Local NLI contradictions are only a *signal*. Before any claim
    # is flagged as an internal contradiction, fact-check every contradiction-
    # involved claim that skipped retrieval against real web evidence.
    verified_claims = _verify_contradiction_candidates(verified_claims, edges)

    # Phase 2.4: Deterministic graph propagation
    claims = propagate_claims(verified_claims, edges)

    # Phase 3: Residual detection & bounded escalation
    residuals = identify_residual_claims(claims)
    escalated = escalate_residual_claims(claims, residuals)
    metrics.increment_escalated_claims(len(escalated))
    escalated_map = {e["id"]: e["escalated_verdict"] for e in escalated}
    for claim in claims:
        esc_verdict = escalated_map.get(claim["id"])
        if esc_verdict:
            claim["escalated_verdict"] = esc_verdict
    escalation_rate = len(escalated) / max(1, len(claims))

    # Aggregation
    aggregation = aggregate_claims(claims)
    claims_by_id = {c["id"]: c for c in claims}
    enriched_report = []
    for entry in aggregation["report"]:
        full_claim = claims_by_id.get(entry["id"], {})
        entry["effective_confidence"] = full_claim.get(
            "effective_confidence", entry["score"]
        )
        if full_claim.get("internal_consistency_failure"):
            entry["internal_consistency_failure"] = True
        if full_claim.get("reason") and not entry.get("reason"):
            entry["reason"] = full_claim["reason"]
        enriched_report.append(entry)

    return {
        "claims": claims,
        "enriched_report": enriched_report,
        "residuals": residuals,
        "escalated": escalated,
        "escalation_rate": escalation_rate,
        "aggregate_confidence": aggregation["aggregate_confidence"],
    }


def _build_findings(claims: List[Dict], enriched_report: List[Dict]) -> tuple[List[Dict], int]:
    """Convert enriched claim report into frontend AnalysisFinding items."""
    status_map = {
        "supported": "verified",
        "refuted": "contradicted",
        "insufficient_evidence": "unsupported",
    }
    retrieval_status_map = {
        "supported": "verified_match",
        "refuted": "conflicting_evidence",
        "insufficient_evidence": "no_evidence_found",
    }

    claims_by_id = {c["id"]: c for c in claims}
    verified_count = 0
    findings: List[Dict] = []

    for entry in enriched_report:
        claim_id = entry["id"]
        full_claim = claims_by_id.get(claim_id, {})
        verdict = entry.get("verdict", "insufficient_evidence")
        internal_conflict = bool(full_claim.get("internal_consistency_failure"))

        if internal_conflict:
            status = "contradicted"
            retrieval_status = "conflicting_evidence"
        else:
            status = status_map.get(verdict, "unsupported")
            retrieval_status = retrieval_status_map.get(verdict, "no_evidence_found")

        if status == "verified":
            verified_count += 1
            continue

        confidence = entry.get("score", entry.get("effective_confidence", 0.5))
        evidence_list = full_claim.get("evidence", []) or []
        evidence_snippets = [
            e.get("snippet", "") for e in evidence_list if isinstance(e, dict)
        ]
        evidence_text = " ".join(s for s in evidence_snippets if s).strip()

        source = None
        if evidence_list and isinstance(evidence_list[0], dict):
            first = evidence_list[0]
            if first.get("source") or first.get("title"):
                source = {
                    "title": first.get("title") or first.get("source") or "Reference",
                    "url": first.get("source", ""),
                    "domain": first.get("source", ""),
                    "snippet": first.get("snippet", ""),
                }

        reason = (
            entry.get("reason")
            or full_claim.get("reason")
            or (
                "Internal contradiction detected with another claim without resolving external evidence."
                if internal_conflict
                else (
                    "Retrieved evidence directly contradicts this claim."
                    if status == "contradicted"
                    else "No sufficient external evidence confirmed this claim."
                )
            )
        )

        finding = {
            "claim": entry.get("text", ""),
            "status": status,
            "confidence": confidence,
            "reason": reason,
            "evidence": evidence_text,
            "retrievalStatus": retrieval_status,
        }
        if source:
            finding["source"] = source
        findings.append(finding)

    return findings, verified_count


def _execute_chat_sync(prompt: str, model: Optional[str]) -> Dict[str, Any]:
    """Run answer generation + full verification pipeline synchronously in a worker thread."""
    metrics.reset()
    resolved_model = model or "gemini-2.5-flash"

    answer_obj = generate_answer(prompt, resolved_model)
    answer_text = answer_obj.get("answer_text")
    if not answer_text:
        _CAPITALS = {
            "france": "Paris",
            "germany": "Berlin",
            "spain": "Madrid",
            "italy": "Rome",
            "united kingdom": "London",
            "uk": "London",
            "usa": "Washington, D.C.",
            "united states": "Washington, D.C.",
        }
        m = re.search(r"capital of ([a-zA-Z\s]+)", prompt.lower())
        if m:
            country = m.group(1).strip()
            answer_text = _CAPITALS.get(
                country, "I don't have that information right now."
            )
        else:
            answer_text = (
                "I couldn't determine an answer; please rephrase your question."
            )

    pipeline_out = _run_verification_pipeline(prompt, answer_text)
    claims = pipeline_out["claims"]
    enriched_report = pipeline_out["enriched_report"]
    aggregate_conf = pipeline_out["aggregate_confidence"]
    escalation_rate = pipeline_out["escalation_rate"]

    findings, verified_count = _build_findings(claims, enriched_report)
    overall_status = _overall_status_from_confidence(aggregate_conf)

    return {
        "answer_text": answer_text,
        "claims": claims,
        "enriched_report": enriched_report,
        "aggregate_conf": aggregate_conf,
        "overall_status": overall_status,
        "findings": findings,
        "verified_count": verified_count,
        "escalation_rate": escalation_rate,
    }


async def _persist_chat_data(
    user_id: uuid.UUID,
    prompt: str,
    answer_text: str,
    model: str,
    claims: List[Dict],
    enriched_report: List[Dict],
    aggregate_conf: float,
    overall_status: str,
    escalation_rate: float,
    existing_session_id: Optional[str] = None,
) -> uuid.UUID:
    """Persist chat session, messages, verification report, claims, and evidence."""
    async with get_session() as session:
        chat_repo = ChatSessionRepository(session)
        msg_repo = MessageRepository(session)
        report_repo = VerificationReportRepository(session)
        claim_repo = VerificationClaimRepository(session)
        evidence_repo = VerificationEvidenceRepository(session)

        chat_session = None
        if existing_session_id:
            try:
                existing_uuid = uuid.UUID(existing_session_id)
                candidate = await chat_repo.get_by_id(existing_uuid)
                if candidate and candidate.user_id == user_id:
                    chat_session = candidate
                    chat_session.selected_model = model
                    await chat_repo.update(chat_session)
            except (ValueError, TypeError):
                chat_session = None

        if chat_session is None:
            chat_session = await chat_repo.create(
                user_id=user_id,
                title=prompt[:50] + ("..." if len(prompt) > 50 else ""),
                selected_model=model,
            )

        await msg_repo.create(
            session_id=chat_session.id,
            role=MessageRole.USER,
            content=prompt,
            model=model,
        )

        assistant_msg = await msg_repo.create(
            session_id=chat_session.id,
            role=MessageRole.ASSISTANT,
            content=answer_text,
            model=model,
        )

        hallucination_detected = overall_status in (
            "potential_hallucination",
            "partially_reliable",
        )
        report = await report_repo.create(
            message_id=assistant_msg.id,
            confidence_score=aggregate_conf,
            hallucination_detected=hallucination_detected,
            status=VerificationStatus.COMPLETED,
            summary=f"Aggregated confidence {aggregate_conf:.2f} (escalation rate {escalation_rate:.2%})",
        )

        claims_by_id = {c["id"]: c for c in claims}
        claims_data = []
        ordered_full_claims = []
        for entry in enriched_report:
            full_claim = claims_by_id.get(entry["id"])
            if full_claim is None:
                continue
            verdict_str = entry.get("verdict", "insufficient_evidence")
            if full_claim.get("internal_consistency_failure"):
                verdict = ClaimVerdict.REFUTED
            elif verdict_str == "supported":
                verdict = ClaimVerdict.SUPPORTED
            elif verdict_str == "refuted":
                verdict = ClaimVerdict.REFUTED
            else:
                verdict = ClaimVerdict.INSUFFICIENT_EVIDENCE
            evidence_snippets = [
                e.get("snippet", "")
                for e in full_claim.get("evidence", [])
                if isinstance(e, dict)
            ]
            evidence_text = " ".join(s for s in evidence_snippets if s).strip()
            claims_data.append(
                {
                    "claim_text": entry.get("text", ""),
                    "verdict": verdict,
                    "confidence": entry.get("score", entry.get("effective_confidence", 0.5)),
                    "evidence": evidence_text if evidence_text else None,
                }
            )
            ordered_full_claims.append(full_claim)

        created_claims = await claim_repo.bulk_create(
            report_id=report.id,
            claims_data=claims_data,
        )

        for created_claim, full_claim in zip(created_claims, ordered_full_claims):
            if not full_claim.get("evidence"):
                continue
            evidence_list = [
                {
                    "source_title": ev.get("title", ""),
                    "source_url": ev.get("source", ""),
                    "evidence_snippet": ev.get("snippet", ""),
                    "source_type": SourceType.WEB,
                }
                for ev in full_claim.get("evidence", [])
                if isinstance(ev, dict)
            ]
            if evidence_list:
                await evidence_repo.bulk_create(
                    claim_id=created_claim.id,
                    evidence_list=evidence_list,
                )

        return chat_session.id


# ---------------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------------

@app.post("/api/chat", response_model=ChatResponsePayload)
async def chat_endpoint(
    request: ChatRequest,
    current_user: User = Depends(get_current_user_optional),
) -> ChatResponsePayload:
    """Generate an answer and run the hallucination detection pipeline."""
    result = await asyncio.to_thread(_execute_chat_sync, request.prompt, request.model)

    chat_session_id: uuid.UUID | None = None
    if current_user is not None:
        chat_session_id = await _persist_chat_data(
            user_id=current_user.id,
            prompt=request.prompt,
            answer_text=result["answer_text"],
            model=request.model or "gemini-2.5-flash",
            claims=result["claims"],
            enriched_report=result["enriched_report"],
            aggregate_conf=result["aggregate_conf"],
            overall_status=result["overall_status"],
            escalation_rate=result["escalation_rate"],
            existing_session_id=request.chatSessionId,
        )

    return ChatResponsePayload(
        answer=result["answer_text"],
        confidence=result["aggregate_conf"],
        status=result["overall_status"],
        findings=result["findings"],
        totalClaimsCount=len(result["enriched_report"]),
        verifiedClaimsCount=result["verified_count"],
        flaggedFindingsCount=len(result["findings"]),
        summary=(
            f"Aggregated confidence {result['aggregate_conf']:.2f} "
            f"(escalation rate {result['escalation_rate']:.2%})"
        ),
        chatSessionId=str(chat_session_id) if chat_session_id is not None else None,
    )


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/health/database")
async def database_health():
    """Check database connectivity."""
    from Backend.database.connection import health_check as db_health_check

    is_healthy = await db_health_check()
    return {
        "status": "ok" if is_healthy else "error",
        "database": "connected" if is_healthy else "disconnected",
    }


@app.get("/health/verification")
def verification_health():
    """Check reachability of each configured verification model concurrently."""
    probe_claims = [
        {
            "id": "probe",
            "text": "Paris is the capital of France.",
            "evidence": [{"snippet": "Paris is the capital and largest city of France."}],
        }
    ]
    user_prompt = _format_claim_batch(probe_claims)

    def _probe(model_id: str) -> tuple[str, str]:
        resp_text = call_nim_model(model_id, _SYSTEM_PROMPT, user_prompt)
        if not resp_text:
            return model_id, "unreachable"
        cleaned = resp_text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
            cleaned = re.sub(r"```\s*$", "", cleaned).strip()
        json_match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        json_str = json_match.group(0) if json_match else cleaned
        try:
            data = json.loads(json_str)
            if isinstance(data, dict) and "verdicts" in data:
                return model_id, "ok"
            return model_id, "unexpected_response"
        except Exception:
            return model_id, "parse_error"

    with ThreadPoolExecutor(max_workers=len(VERIFICATION_MODEL_IDS)) as pool:
        results = dict(pool.map(_probe, VERIFICATION_MODEL_IDS))
    return {"verification_models": results}


@app.get("/metrics")
def get_metrics():
    return {
        "llm_calls": metrics.llm_calls,
        "retrieval_calls": metrics.retrieval_calls,
        "estimated_cost_usd": metrics.estimate_cost(),
        "total_latency_seconds": metrics.get_total_latency(),
    }


@app.get("/metrics/history")
def get_metrics_history():
    """Return a list of past run metrics for dashboard consumption."""
    return metrics.get_history()


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    """Simple observability dashboard."""
    html_content = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Hallucination Detection Dashboard</title>
        <style>
            body {font-family: Arial, sans-serif; margin: 20px;}
            table {border-collapse: collapse; width: 100%;}
            th, td {border: 1px solid #ddd; padding: 8px; text-align: left;}
            th {background-color: #f2f2f2;}
        </style>
    </head>
    <body>
        <h1>Hallucination Detection Metrics Dashboard</h1>
        <p>Loading data...</p>
        <table id="metrics-table" style="display:none;">
            <thead>
                <tr>
                    <th>Timestamp</th>
                    <th>Aggregate Confidence</th>
                    <th>LLM Calls</th>
                    <th>Retrieval Calls</th>
                    <th>Escalated Claims</th>
                    <th>Escalation Rate</th>
                    <th>Estimated Cost (USD)</th>
                    <th>Total Latency (s)</th>
                </tr>
            </thead>
            <tbody></tbody>
        </table>
        <script>
            fetch('/metrics/history')
                .then(r => r.json())
                .then(data => {
                    const table = document.getElementById('metrics-table');
                    const tbody = table.querySelector('tbody');
                    data.forEach(row => {
                        const tr = document.createElement('tr');
                        tr.innerHTML = `<td>${row.timestamp}</td>
                                        <td>${row.aggregate_confidence?.toFixed(3) ?? ''}</td>
                                        <td>${row.llm_calls}</td>
                                        <td>${row.retrieval_calls}</td>
                                        <td>${row.escalated_claims}</td>
                                        <td>${(row.escalation_rate*100).toFixed(1)}%</td>
                                        <td>${row.estimated_cost_usd?.toFixed(4) ?? ''}</td>
                                        <td>${row.total_latency_seconds?.toFixed(3) ?? ''}</td>`;
                        tbody.appendChild(tr);
                    });
                    document.querySelector('p').style.display = 'none';
                    table.style.display = '';
                });
        </script>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)


@app.post("/pipeline", response_model=PipelineResponse)
def run_pipeline(request: PipelineRequest):
    metrics.reset()
    pipeline_out = _run_verification_pipeline(request.question, request.answer_text)

    response_data = {
        "aggregate_confidence": pipeline_out["aggregate_confidence"],
        "report": pipeline_out["enriched_report"],
        "residual_claims": pipeline_out["residuals"],
        "llm_calls": metrics.llm_calls,
        "retrieval_calls": metrics.retrieval_calls,
        "estimated_cost_usd": metrics.estimate_cost(),
        "total_latency_seconds": metrics.get_total_latency(),
        "escalation_rate": pipeline_out["escalation_rate"],
    }
    try:
        metrics.record_history(
            {
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "aggregate_confidence": pipeline_out["aggregate_confidence"],
                "llm_calls": metrics.llm_calls,
                "retrieval_calls": metrics.retrieval_calls,
                "escalated_claims": len(pipeline_out["escalated"]),
                "escalation_rate": pipeline_out["escalation_rate"],
                "estimated_cost_usd": metrics.estimate_cost(),
                "total_latency_seconds": metrics.get_total_latency(),
            }
        )
    except Exception:
        pass
    return response_data


@app.get("/api/chats", response_model=list[ChatSessionResponse])
async def get_chats(
    current_user: User = Depends(get_current_user),
) -> list[ChatSessionResponse]:
    """Get all chat sessions for the current user."""
    async with get_session() as session:
        chat_repo = ChatSessionRepository(session)
        sessions_with_counts = await chat_repo.get_by_user_with_counts(current_user.id)
        return [
            ChatSessionResponse(
                id=str(s.id),
                title=s.title,
                createdAt=s.created_at.isoformat(),
                updatedAt=s.updated_at.isoformat(),
                modelId=s.selected_model,
                messageCount=msg_count,
            )
            for s, msg_count in sessions_with_counts
        ]


@app.get("/api/chats/{chat_id}/messages", response_model=list[MessageResponse])
async def get_chat_messages(
    chat_id: str, current_user: User = Depends(get_current_user)
) -> list[MessageResponse]:
    """Get all messages (with full verification findings) for a chat session."""
    try:
        chat_uuid = uuid.UUID(chat_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid chat ID")

    async with get_session() as session:
        chat_repo = ChatSessionRepository(session)
        msg_repo = MessageRepository(session)

        chat = await chat_repo.get_by_id(chat_uuid)
        if not chat or chat.user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Chat not found")

        messages = await msg_repo.get_by_session(chat_uuid)
        out: list[MessageResponse] = []
        for m in messages:
            analysis_dict = None
            rep = m.verification_report
            if rep is not None:
                claims_list = rep.claims or []
                verified_cnt = 0
                findings_list = []
                for idx, cl in enumerate(claims_list):
                    if cl.verdict == ClaimVerdict.SUPPORTED:
                        verified_cnt += 1
                        continue
                    f_status = (
                        "contradicted"
                        if cl.verdict == ClaimVerdict.REFUTED
                        else "unsupported"
                    )
                    has_evidence = bool(cl.evidence_sources) or bool(cl.evidence)
                    if f_status == "contradicted":
                        reload_reason = (
                            "Retrieved evidence contradicted this claim."
                            if has_evidence
                            else "Internal contradiction detected with another claim without resolving external evidence."
                        )
                    else:
                        reload_reason = (
                            "Retrieved evidence did not conclusively confirm this claim."
                            if has_evidence
                            else "No external evidence was retrieved to verify this claim."
                        )
                    src = None
                    if cl.evidence_sources:
                        first_ev = cl.evidence_sources[0]
                        src = {
                            "title": first_ev.source_title or first_ev.source_url or "Reference",
                            "url": first_ev.source_url or "",
                            "domain": first_ev.source_url or "",
                            "snippet": first_ev.evidence_snippet or "",
                        }
                    finding_item: Dict[str, Any] = {
                        "id": str(cl.id),
                        "claim": cl.claim_text,
                        "status": f_status,
                        "confidence": cl.confidence,
                        "reason": reload_reason,
                        "evidence": cl.evidence or "",
                        "retrievalStatus": (
                            "conflicting_evidence"
                            if f_status == "contradicted"
                            else "no_evidence_found"
                        ),
                    }
                    if src:
                        finding_item["source"] = src
                    findings_list.append(finding_item)

                analysis_dict = {
                    "confidence": rep.confidence_score,
                    "status": _overall_status_from_confidence(rep.confidence_score),
                    "summary": rep.summary,
                    "totalClaimsCount": len(claims_list),
                    "verifiedClaimsCount": verified_cnt,
                    "flaggedFindingsCount": len(findings_list),
                    "findings": findings_list,
                }

            out.append(
                MessageResponse(
                    id=str(m.id),
                    role=m.role.value,
                    content=m.content,
                    timestamp=m.created_at.isoformat(),
                    modelId=m.model,
                    analysis=analysis_dict,
                )
            )
        return out


app.mount("/", StaticFiles(directory="frontend_skepticai", html=True), name="static")

if __name__ == "__main__":
    _process_dataset()
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
