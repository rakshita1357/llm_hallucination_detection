from main import PipelineRequest, run_pipeline


def test_contradiction_detection(monkeypatch):
    # Ensure offline deterministic path with no external evidence so NLI + graph propagation triggers
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("NVIDIA_NIM_API", raising=False)
    monkeypatch.delenv("NVIDIA_NIM_API_2", raising=False)
    monkeypatch.delenv("EXA_API_KEY", raising=False)

    req = PipelineRequest(question="", answer_text="The sky is blue. The sky is red.")
    result = run_pipeline(req)
    report = result.get("report", [])
    assert len(report) >= 2
    for claim in report:
        assert claim.get("internal_consistency_failure") is True
