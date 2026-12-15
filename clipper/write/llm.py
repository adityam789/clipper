"""LLM provider switch: Gemini free tier, Groq free tier, or Ollama locally.

Every provider is asked for a JSON object and returns raw text; parsing and
schema validation live in planner.py so a bad answer can be retried with feedback.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable

import httpx

from clipper.config import LLMSettings

# (system prompt, user prompt) -> raw text that should hold one JSON object
LLMFn = Callable[[str, str], str]

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
PROVIDERS = ("gemini", "groq", "ollama")


class LLMError(RuntimeError):
    pass


def _key(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise LLMError(f"{name} is not set. Add it to .env (see .env.example) or switch llm.provider.")
    return value


def _post(client: httpx.Client, url: str, *, headers: dict, body: dict, provider: str) -> dict:
    try:
        resp = client.post(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        hint = " Is `ollama serve` running?" if provider == "ollama" else ""
        raise LLMError(f"{provider} request failed: {exc}.{hint}") from exc
    if resp.status_code >= 400:
        raise LLMError(f"{provider} returned HTTP {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def make_llm(settings: LLMSettings, client: httpx.Client | None = None, temperature: float = 0.7) -> LLMFn:
    """Build the completion function for settings.provider. `client` is injectable for tests."""
    provider = settings.provider
    if provider not in PROVIDERS:
        raise LLMError(f"unknown llm.provider '{provider}' (known: {', '.join(PROVIDERS)})")
    model = settings.models.get(provider)
    if not model:
        raise LLMError(f"no model configured for provider '{provider}' in llm.models")
    http = client or httpx.Client(timeout=settings.timeout_s)

    def call(system: str, user: str) -> str:
        if provider == "ollama":
            host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
            if not host.startswith("http"):
                host = f"http://{host}"
            data = _post(
                http, f"{host}/api/chat", headers={}, provider=provider,
                body={
                    "model": model, "stream": False, "format": "json",
                    "options": {"temperature": temperature},
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                },
            )
            return data["message"]["content"]
        if provider == "groq":
            data = _post(
                http, GROQ_URL, headers={"Authorization": f"Bearer {_key('GROQ_API_KEY')}"}, provider=provider,
                body={
                    "model": model, "temperature": temperature,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                },
            )
            return data["choices"][0]["message"]["content"]
        data = _post(  # gemini
            http, GEMINI_URL.format(model=model), headers={"x-goog-api-key": _key("GEMINI_API_KEY")}, provider=provider,
            body={
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": temperature},
            },
        )
        try:
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError) as exc:
            raise LLMError(f"gemini returned no text (blocked or empty): {str(data)[:300]}") from exc

    return call


def parse_json_object(raw: str) -> dict:
    """Parse the model's reply as one JSON object, tolerating ```json fences and chatter."""
    text = raw.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("reply is not JSON") from None
        try:
            value = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ValueError(f"reply is not valid JSON ({exc.msg})") from exc
    if not isinstance(value, dict):
        raise ValueError("reply must be a JSON object, not a list or scalar")
    return value
