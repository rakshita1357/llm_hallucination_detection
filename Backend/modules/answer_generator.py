"""Answer generation module — responsible for generating original LLM answers.

Produces the original LLM answer together with token-level metadata required
by P1.2 (token logprob entropy computation). Always returns a dictionary with
the same keys even when the real LLM is not configured.

Active generation backends (verified live):
    - Google Gemini via Backend.modules.genai_client (`gemini-2.5-flash`,
      `gemini-3.1-flash-lite`)
    - NVIDIA NIM (OpenAI-compatible endpoint, `enable_thinking=False` for low
      latency and non-empty visible content):
      `nvidia/nemotron-3.5-super-vl-120b-a12b`,
      `nvidia/nemotron-3.5-lightning-30b-a3b`
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv

from Backend.modules.genai_client import generate as genai_generate

load_dotenv()

# Active default model names
GEMINI_MODEL_NAME = "gemini-2.5-flash"
NVIDIA_NIM_MODEL_NAME = "nvidia/nemotron-3.5-super-vl-120b-a12b"
NVIDIA_NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"

# Map UI / legacy / retired model IDs to active live endpoints
_GEMINI_MODEL_ALIASES: Dict[str, str] = {
    "gemini-2.5-flash": "gemini-2.5-flash",
    "gemini-2-5-flash": "gemini-2.5-flash",
    "gemini-2.5-pro": "gemini-2.5-flash",      # 2.5-pro deprecated for new keys
    "gemini-2-5-pro": "gemini-2.5-flash",
    "gemini-3.1-flash-lite": "gemini-3.1-flash-lite",
    "gemini-3-1-flash-lite": "gemini-3.1-flash-lite",
    "gemini-3.6-flash": "gemini-2.5-flash",    # avoid 30s+ latency
    "gemini-3-1-pro": "gemini-2.5-flash",
}

_NIM_MODEL_ALIASES: Dict[str, str] = {
    "nvidia/nemotron-3.5-super-vl-120b-a12b": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "nvidia/nemotron-3.5-lightning-30b-a3b": "nvidia/nemotron-3.5-lightning-30b-a3b",
    # Legacy retired models mapped to fast active equivalents
    "nvidia/nemotron-3-super-120b-a12b": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "google/gemma-4-31b-it": "nvidia/nemotron-3.5-lightning-30b-a3b",
}


def _get_google_api_key() -> Optional[str]:
    """Read the Google API key from the environment; never hard-code it."""
    return os.getenv("GOOGLE_API_KEY")


def _get_nvidia_nim_api_key() -> Optional[str]:
    """Read the NVIDIA NIM API key from the environment; never hard-code it."""
    return os.getenv("NVIDIA_NIM_API") or os.getenv("NVIDIA_NIM_API_2")


def _fallback_answer(question: str) -> str:
    """Deterministic fallback answer for simple capital queries.

    Used when no API key is configured for the selected generation model.
    """
    _CAPITALS = {
        "france": "Paris",
        "germany": "Berlin",
        "spain": "Madrid",
        "italy": "Rome",
        "united kingdom": "London",
        "uk": "London",
        "usa": "Washington, D.C.",
        "united states": "Washington, D.C.",
        "australia": "Canberra",
    }
    m = re.search(r"capital of ([a-zA-Z\s]+)", question.lower())
    if m:
        country = m.group(1).strip()
        capital = _CAPITALS.get(country)
        if capital:
            return f"The capital of {country.title()} is {capital}."
        return "I don't have that information right now."
    return "I couldn't determine an answer; please rephrase your question."


def _call_gemini_generate(question: str, model_name: str = GEMINI_MODEL_NAME) -> Dict[str, Any]:
    """Call Gemini to generate an answer via the google-genai SDK."""
    response = genai_generate(
        model=model_name,
        prompt=question,
        temperature=0.7,
        max_output_tokens=2048,
        thinking_budget=0,
    )

    if response is None:
        raise RuntimeError("GOOGLE_API_KEY not configured")

    answer_text = (response.text or "").strip()

    token_ids: List[int] = []
    token_logprobs: List[float] = []
    offsets: List[Tuple[int, int]] = []

    return {
        "answer_text": answer_text,
        "token_ids": token_ids,
        "logprobs": token_logprobs,
        "offsets": offsets,
        "generation_successful": True,
        "metadata": {
            "model": model_name,
            "question": question,
            "api_key_present": True,
            "note": "Token logprobs not available from Gemini API",
            "thoughts_token_count": getattr(
                getattr(response, "usage_metadata", None),
                "thoughts_token_count",
                None,
            ),
        },
    }


def generate_answer(
    question: str, generation_model: Optional[str] = GEMINI_MODEL_NAME
) -> Dict[str, Any]:
    """Generate an LLM answer using the selected generation model.

    Supports Google Gemini and NVIDIA NIM models. Maps legacy/retired model
    IDs to active fast replacements and falls back cleanly when API keys are
    unavailable.
    """
    requested_model = (generation_model or GEMINI_MODEL_NAME).strip()
    model_key = requested_model.lower()

    # -------------------------------------------------
    # Gemini generation path
    # -------------------------------------------------
    if model_key in _GEMINI_MODEL_ALIASES or "gemini" in model_key:
        resolved_model = _GEMINI_MODEL_ALIASES.get(model_key, GEMINI_MODEL_NAME)
        api_key = _get_google_api_key()
        if not api_key:
            answer_text = _fallback_answer(question)
            print("[GEMINI CALL SKIPPED] GOOGLE_API_KEY not configured")
            return {
                "answer_text": answer_text,
                "token_ids": None,
                "logprobs": None,
                "offsets": None,
                "generation_successful": False,
                "metadata": {
                    "reason": "GOOGLE_API_KEY_not_configured",
                    "model": resolved_model,
                    "question": question,
                },
            }
        try:
            return _call_gemini_generate(question, resolved_model)
        except Exception as e:
            print(f"[GEMINI CALL FAILED] model={resolved_model!r} err={e!r}")
            fallback_text = _fallback_answer(question)
            return {
                "answer_text": fallback_text,
                "token_ids": None,
                "logprobs": None,
                "offsets": None,
                "generation_successful": False,
                "metadata": {
                    "reason": f"gemini_call_failed: {e}",
                    "model": resolved_model,
                    "question": question,
                },
            }

    # -------------------------------------------------
    # NVIDIA NIM generation path (OpenAI-compatible endpoint)
    # -------------------------------------------------
    if (
        model_key in _NIM_MODEL_ALIASES
        or "gpt" in model_key
        or "nim" in model_key
        or "nvidia" in model_key
        or "nemotron" in model_key
        or "gemma" in model_key
    ):
        resolved_model = _NIM_MODEL_ALIASES.get(model_key, NVIDIA_NIM_MODEL_NAME)
        try:
            from openai import OpenAI
        except Exception:
            print("[OPENAI PACKAGE NOT AVAILABLE]")
            return {
                "answer_text": _fallback_answer(question),
                "token_ids": None,
                "logprobs": None,
                "offsets": None,
                "generation_successful": False,
                "metadata": {
                    "reason": "openai_package_not_available",
                    "model": resolved_model,
                    "question": question,
                },
            }
        api_key = _get_nvidia_nim_api_key()
        if not api_key:
            print("[NVIDIA NIM CALL SKIPPED] NVIDIA_NIM_API not configured")
            return {
                "answer_text": _fallback_answer(question),
                "token_ids": None,
                "logprobs": None,
                "offsets": None,
                "generation_successful": False,
                "metadata": {
                    "reason": "NVIDIA_NIM_API_not_configured",
                    "model": resolved_model,
                    "question": question,
                },
            }
        try:
            client = OpenAI(
                api_key=api_key,
                base_url=NVIDIA_NIM_BASE_URL,
                timeout=30.0,
                max_retries=1,
            )
            response = client.chat.completions.create(
                model=resolved_model,
                messages=[{"role": "user", "content": question}],
                temperature=0.7,
                max_tokens=2048,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            )
            raw_content = response.choices[0].message.content
            answer_text = (raw_content or "").strip()
            if not answer_text:
                raise RuntimeError(f"NIM model {resolved_model} returned empty content")
            return {
                "answer_text": answer_text,
                "token_ids": None,
                "logprobs": None,
                "offsets": None,
                "generation_successful": True,
                "metadata": {
                    "model": resolved_model,
                    "question": question,
                    "api_key_present": True,
                },
            }
        except Exception as e:
            print(f"[NVIDIA NIM CALL FAILED] model={resolved_model!r} err={e!r}")
            # Fall back to Gemini if available before falling back to static answer
            if _get_google_api_key():
                try:
                    return _call_gemini_generate(question, GEMINI_MODEL_NAME)
                except Exception:
                    pass
            return {
                "answer_text": _fallback_answer(question),
                "token_ids": None,
                "logprobs": None,
                "offsets": None,
                "generation_successful": False,
                "metadata": {
                    "reason": f"nvidia_nim_call_failed: {e}",
                    "model": resolved_model,
                    "question": question,
                },
            }

    # -------------------------------------------------
    # Unknown or unsupported generation model – fallback
    # -------------------------------------------------
    print(f"[UNSUPPORTED GENERATION MODEL] {requested_model!r}")
    return {
        "answer_text": _fallback_answer(question),
        "token_ids": None,
        "logprobs": None,
        "offsets": None,
        "generation_successful": False,
        "metadata": {
            "reason": "unsupported_generation_model",
            "model": requested_model,
            "question": question,
        },
    }
