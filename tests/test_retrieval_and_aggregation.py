import json

from fastapi.testclient import TestClient
import pytest

from Backend.modules.aggregation import aggregate_claims
from Backend.modules.answer_generator import generate_answer
from Backend.modules.nim_verification import verify_claims
from Backend.modules.retrieval import _EVIDENCE_CACHE, retrieve_for_claims
from main import app


class DummyResponse:
    def __init__(self, json_data, status_code=200):
        self._json = json_data
        self.status_code = status_code

    def json(self):
        return self._json

    def raise_for_status(self):
        if not (200 <= self.status_code < 300):
            raise Exception(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def set_dummy_exa_key(monkeypatch):
    _EVIDENCE_CACHE.clear()
    monkeypatch.setenv("EXA_API_KEY", "dummy-key")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("NVIDIA_NIM_API", raising=False)
    monkeypatch.delenv("NVIDIA_NIM_API_2", raising=False)
    yield


def test_exa_retrieval_mock(monkeypatch):
    def mock_post(url, json, headers, timeout):
        assert url == "https://api.exa.ai/search"
        return DummyResponse(
            {
                "results": [
                    {
                        "title": "Example Title",
                        "url": "https://example.com",
                        "contents": {"highlights": "Example snippet containing answer."},
                    }
                ]
            }
        )

    monkeypatch.setattr("requests.post", mock_post)

    claim = {
        "id": "c1",
        "text": "Test claim",
        "self_confidence": 0.4,
        "needs_retrieval": True,
        "search_query": "test query",
    }
    enriched = retrieve_for_claims([claim])
    assert enriched[0]["evidence"]
    ev = enriched[0]["evidence"][0]
    assert ev["snippet"] == "Example snippet containing answer."
    assert ev["source"] == "https://example.com"
    assert ev["title"] == "Example Title"


def test_aggregation_uses_self_confidence():
    claims = [
        {
            "id": "c1",
            "text": "A simple true claim.",
            "verdict": "insufficient_evidence",
            "self_confidence": 0.9,
            "needs_retrieval": False,
        }
    ]
    result = aggregate_claims(claims)
    assert result["aggregate_confidence"] == pytest.approx(0.114, rel=1e-2)
    assert result["report"][0]["score"] == pytest.approx(0.114, rel=1e-2)


def test_refuted_claim_scores_low_with_strong_evidence():
    claims = [
        {
            "id": "c1",
            "text": "The Eiffel Tower is in Berlin.",
            "verdict": "refuted",
            "self_confidence": 0.99,
            "evidence": [
                {"source": "https://en.wikipedia.org/wiki/Eiffel_Tower", "snippet": "Located in Paris, France." * 20},
                {"source": "https://britannica.com/eiffel", "snippet": "Located in Paris, France." * 20},
            ],
            "_verifier_results": ["refuted", "refuted", "refuted"],
        }
    ]
    result = aggregate_claims(claims)
    assert result["aggregate_confidence"] <= 0.1


def test_high_confidence_skip_bypasses_call2():
    claims = [
        {
            "id": "c1",
            "text": "A 3,500-mile 4-minute EV battery claim is a hoax.",
            "self_confidence": 0.99,
            "needs_retrieval": False,
            "evidence": [],
        }
    ]
    verified = verify_claims(claims)
    assert verified[0]["verdict"] == "supported"
    assert verified[0]["verification_path"] == "high_confidence_skip"
    agg = aggregate_claims(verified)
    assert agg["aggregate_confidence"] >= 0.85


def test_generate_answer_handles_none_and_retired_models():
    res_none = generate_answer("What is the capital of France?", None)
    assert "Paris" in res_none["answer_text"]

    res_gemma = generate_answer("What is the capital of France?", "google/gemma-4-31b-it")
    assert "Paris" in res_gemma["answer_text"]


def test_chat_endpoint_integration(monkeypatch):
    client = TestClient(app)

    def mock_exa_post(url, json, headers, timeout):
        return DummyResponse(
            {
                "results": [
                    {
                        "title": "France Capital",
                        "url": "https://en.wikipedia.org/wiki/Paris",
                        "contents": {"highlights": "Paris is the capital of France."},
                    }
                ]
            }
        )

    monkeypatch.setattr("requests.post", mock_exa_post)

    def mock_call_nim_model(model_id, system_prompt, user_prompt):
        return json.dumps(
            {
                "verdicts": [
                    {
                        "id": "c1",
                        "verdict": "supported",
                        "reason": "Wikipedia confirms Paris is the capital of France.",
                    }
                ]
            }
        )

    monkeypatch.setattr("Backend.modules.nim_verification.call_nim_model", mock_call_nim_model)

    response = client.post(
        "/api/chat",
        json={
            "prompt": "What is the capital of France?",
            "model": "gemini-2.5-flash",
            "attachments": [],
            "history": [],
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert "Paris" in payload["answer"]
    assert payload["confidence"] >= 0.85
    assert payload["status"] == "verified"
    assert payload["findings"] == []
