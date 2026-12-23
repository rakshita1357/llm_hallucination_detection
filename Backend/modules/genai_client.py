"""Shared google-genai client helper.

Centralizes Gemini access via the modern `google-genai` SDK (replaces the
deprecated `google.generativeai` package). All modules that call Gemini
should go through `generate()` or `get_client()` here instead of importing
google.generativeai directly, so thinking-budget and AFC behavior are
consistent everywhere.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Optional

_client = None
_client_lock = threading.Lock()


def get_client():
    """Lazily construct and cache a genai.Client using GOOGLE_API_KEY."""
    global _client
    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        return None
    if _client is not None:
        return _client
    with _client_lock:
        if _client is not None:
            return _client
        from google import genai
        _client = genai.Client(api_key=api_key)
    return _client


def _supports_zero_thinking_budget(model: str) -> bool:
    """Return True if the Gemini model accepts thinking_budget=0."""
    m = model.lower()
    # Gemini 2.5 Flash models accept thinking_budget=0 cleanly.
    # Gemini 3.1 flash-lite and 3.5+ flash-lite models reject thinking_budget=0 with 400.
    return "2.5-flash" in m


def generate(
    model: str,
    prompt: str,
    temperature: float = 0.7,
    max_output_tokens: int = 2048,
    thinking_budget: Optional[int] = 0,
) -> Optional[Any]:
    """Call Gemini via google-genai and return the raw response object.

    Disables thinking tokens for Gemini 2.5 Flash models so the full
    max_output_tokens budget goes to visible output, and disables automatic
    function calling (AFC) to avoid SDK warning noise on non-tool calls.

    Returns None if no API key is configured. Raises on API errors so
    callers can decide how to fall back.
    """
    client = get_client()
    if client is None:
        return None

    from google.genai import types

    config_kwargs: dict[str, Any] = {
        "temperature": temperature,
        "max_output_tokens": max_output_tokens,
    }

    if thinking_budget is not None and _supports_zero_thinking_budget(model):
        config_kwargs["thinking_config"] = types.ThinkingConfig(
            thinking_budget=thinking_budget
        )

    # Disable AFC to suppress "Direct use of automatic function calling..." warnings
    if hasattr(types, "AutomaticFunctionCallingConfig"):
        config_kwargs["automatic_function_calling"] = (
            types.AutomaticFunctionCallingConfig(disable=True)
        )

    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(**config_kwargs),
    )
    return response
