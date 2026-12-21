"""SearXNG wrapper for overlay_desc backed by unified llm_pipeline.searx_prefetch."""

from __future__ import annotations

from pathlib import Path
import sys

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from llm_pipeline.searx_prefetch import (  # noqa: E402, F401
    MAX_WORDS,
    MIN_WORDS,
    SearxCache,
    fetch_or_cache,
    normalize_query,
)


def search_context(
    cache: SearxCache,
    client: httpx.Client,
    url: str,
    query: str,
    limit: int,
    language: str,
    delay: float,
    engines: str = "",
    name: str = "",
) -> str:
    """Return snippets ('' when empty). Raises httpx.ConnectError if SearXNG is down."""
    key_name = (name or (query.split()[0] if query.split() else "")).strip()
    if not key_name:
        return ""
    text = fetch_or_cache(
        cache=cache,
        client=client,
        url=url,
        name=key_name,
        query=query,
        limit=limit,
        language=language,
        delay=delay,
        engines=engines,
    )
    cache.flush()
    return text
