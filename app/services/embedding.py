"""
Vector Embedding Service (Multi-Transport Resilient 768-d Gemini Embeddings).

Uses Google Gemini Embedding model (`gemini-embedding-001`) with `outputDimensionality=768`
so all vectors remain 100% compatible with the pgvector `vector(768)` HNSW column on Supabase:
  1. Primary: Google AI Studio Direct (`GOOGLE_API_KEY`) — zero-cost fast path when IP is supported.
  2. Secondary Fallback: OpenRouter Embeddings API (`google/gemini-embedding-001`, `dimensions: 768`)
     automatically triggered on Google 400 geo-block (`User location is not supported`) or 429,
     with a 15-minute in-memory circuit breaker to avoid repeated latency on geo-blocked servers.
"""

import asyncio
import time
import httpx

from app.core.config import settings

GOOGLE_EMBEDDING_API_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:embedContent"
)
OPENROUTER_EMBEDDING_API_URL = "https://openrouter.ai/api/v1/embeddings"
OPENROUTER_EMBEDDING_MODEL = "google/gemini-embedding-001"
EMBEDDING_DIMENSION = 768

_GEO_BLOCK_TTL_SECONDS = 900.0  # 15 minutes
_google_geo_blocked_until: float = 0.0


def _find_openrouter_key() -> str:
    """Return any configured OpenRouter API key (`sk-or-v1-...`) across settings."""
    for candidate in (
        settings.OPENROUTER_API_KEY,
        settings.DEEPSEEK_API_KEY,
        settings.OPENAI_API_KEY,
        settings.ANTHROPIC_API_KEY,
    ):
        if candidate and candidate.startswith("sk-or-v1-"):
            return candidate
    return ""


def _is_google_fallback_error(status_code: int, body_text: str) -> bool:
    """Return True if Google Direct failed due to geo-block (400) or rate-limit (429)."""
    if status_code == 429:
        return True
    if status_code == 400:
        lower = (body_text or "").lower()
        if "user location is not supported" in lower or "failed_precondition" in lower:
            return True
    return False


def _mark_google_geo_blocked() -> None:
    global _google_geo_blocked_until
    _google_geo_blocked_until = time.monotonic() + _GEO_BLOCK_TTL_SECONDS


def reset_embedding_circuit_breaker() -> None:
    """Reset the in-memory Google geo-block cache (useful for tests)."""
    global _google_geo_blocked_until
    _google_geo_blocked_until = 0.0


async def _embed_via_google_direct(text: str, api_key: str) -> list[float]:
    payload = {
        "model": "models/gemini-embedding-001",
        "content": {"parts": [{"text": text}]},
        "outputDimensionality": EMBEDDING_DIMENSION,
    }
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(GOOGLE_EMBEDDING_API_URL, json=payload, headers=headers)
        if response.status_code != 200:
            if _is_google_fallback_error(response.status_code, response.text):
                if response.status_code == 400:
                    _mark_google_geo_blocked()
            raise RuntimeError(
                f"Gemini Embedding API Error ({response.status_code}): {response.text}"
            )
        data = response.json()
        embedding_values = data.get("embedding", {}).get("values", [])
        if len(embedding_values) != EMBEDDING_DIMENSION:
            raise ValueError(
                f"Expected {EMBEDDING_DIMENSION} dimensions, but got {len(embedding_values)}"
            )
        return embedding_values


async def _embed_via_openrouter(
    texts: list[str],
    openrouter_key: str,
) -> list[list[float]]:
    payload = {
        "model": OPENROUTER_EMBEDDING_MODEL,
        "input": texts if len(texts) > 1 else texts[0],
        "dimensions": EMBEDDING_DIMENSION,
    }
    headers = {
        "Authorization": f"Bearer {openrouter_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            OPENROUTER_EMBEDDING_API_URL,
            json=payload,
            headers=headers,
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"OpenRouter Embedding API Error ({response.status_code}): {response.text}"
            )
        data = response.json()
        items = sorted(data.get("data", []), key=lambda item: item.get("index", 0))
        vectors: list[list[float]] = []
        for item in items:
            vec = item.get("embedding", [])
            if len(vec) != EMBEDDING_DIMENSION:
                raise ValueError(
                    f"Expected {EMBEDDING_DIMENSION} dimensions from OpenRouter, got {len(vec)}"
                )
            vectors.append(vec)
        if len(vectors) != len(texts):
            raise ValueError(
                f"Expected {len(texts)} embeddings from OpenRouter, got {len(vectors)}"
            )
        return vectors


async def get_embedding(
    text: str,
    api_key: str | None = None,
) -> list[float]:
    """
    Generate a 768-dimensional vector embedding for a single text.
    Tries Google Direct first (unless geo-block circuit breaker is active),
    then automatically falls back to OpenRouter `google/gemini-embedding-001` (768-d).
    """
    google_key = api_key or settings.GOOGLE_API_KEY
    openrouter_key = _find_openrouter_key()

    # Fast bypass if Google Direct was recently geo-blocked and OpenRouter is available
    if time.monotonic() < _google_geo_blocked_until and openrouter_key:
        return (await _embed_via_openrouter([text], openrouter_key))[0]

    if google_key:
        try:
            return await _embed_via_google_direct(text, google_key)
        except RuntimeError as exc:
            err_msg = str(exc)
            if openrouter_key and (
                "User location is not supported" in err_msg
                or "FAILED_PRECONDITION" in err_msg
                or "(429)" in err_msg
            ):
                print(f"[EMBEDDING_FALLBACK] Google Direct unavailable, routing to OpenRouter: {err_msg[:140]}")
                return (await _embed_via_openrouter([text], openrouter_key))[0]
            raise

    if openrouter_key:
        return (await _embed_via_openrouter([text], openrouter_key))[0]

    raise ValueError(
        "GOOGLE_API_KEY (or OPENROUTER_API_KEY) is not configured. Please set it in .env."
    )


async def get_embeddings_batch(
    texts: list[str],
    api_key: str | None = None,
    concurrency_limit: int = 5,
) -> list[list[float]]:
    """
    Generate 768-d embeddings for multiple texts.
    Uses OpenRouter batching directly when Google Direct is geo-blocked or unconfigured;
    otherwise uses bounded concurrency against Google Direct with per-item fallback.
    """
    if not texts:
        return []

    google_key = api_key or settings.GOOGLE_API_KEY
    openrouter_key = _find_openrouter_key()

    # Use efficient OpenRouter batch calls when Google is unavailable/geo-blocked
    if openrouter_key and (not google_key or time.monotonic() < _google_geo_blocked_until):
        results: list[list[float]] = []
        batch_size = 32
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            results.extend(await _embed_via_openrouter(batch, openrouter_key))
        return results

    semaphore = asyncio.Semaphore(concurrency_limit)

    async def _embed_with_semaphore(t: str) -> list[float]:
        async with semaphore:
            return await get_embedding(t, api_key=api_key)

    tasks = [_embed_with_semaphore(t) for t in texts]
    return await asyncio.gather(*tasks)
