"""
DeepSeek API client (OpenAI-compatible).
All AI text/vision calls in this project go through here.
"""
import base64
import logging

import openai

log = logging.getLogger("llm")

_BASE_URL = "https://api.deepseek.com"

# Module-level client cache — avoids recreating the connection pool on every call.
_clients: dict[str, openai.OpenAI] = {}


def make_client(api_key: str) -> openai.OpenAI:
    if api_key not in _clients:
        _clients[api_key] = openai.OpenAI(api_key=api_key, base_url=_BASE_URL)
    return _clients[api_key]


def _encode_png(image_bytes: bytes) -> str:
    return base64.b64encode(image_bytes).decode()


def call_text(prompt: str, api_key: str, model: str) -> str:
    """Single-turn text completion (single user message)."""
    client = make_client(api_key)
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.choices[0].message.content


def call_text_system(system: str, user: str, api_key: str, model: str) -> str:
    """Single-turn completion with separate system and user messages.

    Put all static content (instructions, profile) in `system` so it forms a
    stable prefix that DeepSeek can cache. Put only the dynamic per-job content
    in `user`.
    """
    client = make_client(api_key)
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    )
    return resp.choices[0].message.content


def call_vision(prompt: str, image_bytes: bytes | None, api_key: str, model: str) -> str:
    """Single-turn call with optional screenshot. Falls back to text-only if vision is unsupported."""
    client = make_client(api_key)
    if image_bytes:
        content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_encode_png(image_bytes)}"}},
        ]
    else:
        content = prompt
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": content}],
        )
    except openai.BadRequestError:
        log.warning("vision rejected — retrying text-only")
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
        )
    return resp.choices[0].message.content
