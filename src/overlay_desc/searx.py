"""SearXNG cho overlay desc với cache JSONL riêng, dùng chung mọi distro/ngôn ngữ."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import threading
import time

import httpx

from llm_client import query_searx_api

_ASCII_WORDS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+\-]*")
MIN_WORDS = 3
MAX_WORDS = 8


def normalize_query(query: str) -> str | None:
    """Chuẩn hoá truy vấn (tiếng Anh, 3-8 từ). Quá dài thì cắt, quá ngắn thì loại."""
    words = _ASCII_WORDS.findall(query or "")
    if len(words) < MIN_WORDS:
        return None
    return " ".join(w.lower() for w in words[:MAX_WORDS])


class SearxCache:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._data: dict[str, str] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                self._data[item["query"]] = item.get("snippets", "")

    def get(self, query: str) -> str | None:
        return self._data.get(query)

    def put(self, query: str, snippets: str) -> None:
        with self._lock:
            self._data[query] = snippets
            self.path.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "query": query,
                "snippets": snippets,
                "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def search_context(
    cache: SearxCache,
    client: httpx.Client,
    url: str,
    query: str,
    limit: int,
    language: str,
    delay: float,
    engines: str = "",
) -> str:
    """Trả về snippets ('' nếu không có). Ném httpx.ConnectError nếu SearXNG tắt."""
    cached = cache.get(query)
    if cached is not None:
        return cached
    try:
        snippets, _ = query_searx_api(client, url, query, limit, language, engines=engines)
    except httpx.ConnectError:
        raise
    except Exception:
        return ""
    if delay > 0:
        time.sleep(delay)
    cache.put(query, snippets or "")
    return snippets or ""
