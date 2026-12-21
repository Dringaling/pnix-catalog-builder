"""Unified SearXNG cache (keyed by (name, query), max 3 per name) and background prefetcher."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import queue
import re
import threading
import time
from typing import Callable

import httpx

from llm_client import query_searx_api

_ASCII_WORDS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+\-]*")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_NOISE_PHRASES = (
    "the site owner hides the web page description",
)
_TECH_HINTS = (
    "wiki", "github", "arch linux", "gentoo", "void linux",
    "wayland", "linux", "man ", "hyprland", "package",
)

MIN_WORDS = 3
MAX_WORDS = 8
MAX_QUERIES_PER_NAME = 3


def normalize_query(query: str) -> str | None:
    """Normalize an English web search query (3-8 words). Return None if too short."""
    words = _ASCII_WORDS.findall(query or "")
    if len(words) < MIN_WORDS:
        return None
    return " ".join(w.lower() for w in words[:MAX_WORDS])


def clean_snippets(raw: object, pkg: str, max_blocks: int = 3, searx_lang: str = "en") -> str:
    """Filter noise, rank by relevance, and trim SearXNG markdown snippets."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    blocks = [b.strip() for b in re.split(r"(?m)^###\s+", raw.strip()) if b.strip()]
    pkg_low = pkg.lower()
    scored: list[tuple[int, int, str]] = []
    for idx, blk in enumerate(blocks):
        low = blk.lower()
        if any(p in low for p in _NOISE_PHRASES):
            continue
        if searx_lang.startswith("en") and len(_CJK_RE.findall(blk)) >= 4:
            continue
        score = 0
        if pkg_low and pkg_low in low:
            score += 3
        if any(h in low for h in _TECH_HINTS):
            score += 2
        scored.append((score, idx, f"### {blk}"))

    scored.sort(key=lambda t: (-t[0], t[1]))
    return "\n\n".join(b for _, _, b in scored[:max_blocks])


class SearxCache:
    """Thread-safe JSONL cache keyed by (name, query), capped at max_per_name."""

    def __init__(self, path: Path, max_per_name: int = MAX_QUERIES_PER_NAME):
        self.path = path
        self.max_per_name = max(1, max_per_name)
        self._lock = threading.Lock()
        self._by_name: dict[str, list[dict]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                name = str(item.get("name") or "").strip()
                query = str(item.get("query") or "").strip()
                if not name or not query:
                    continue
                rec = {
                    "name": name,
                    "query": query,
                    "snippets": str(item.get("snippets") or ""),
                    "fetched_at": str(item.get("fetched_at") or ""),
                }
                self._upsert_locked(rec)

    def _upsert_locked(self, rec: dict) -> None:
        entries = self._by_name.setdefault(rec["name"], [])
        entries[:] = [e for e in entries if e["query"] != rec["query"]]
        entries.append(rec)
        entries.sort(key=lambda e: e.get("fetched_at") or "")
        if len(entries) > self.max_per_name:
            del entries[: len(entries) - self.max_per_name]

    def get(self, name: str, query: str) -> str | None:
        with self._lock:
            for rec in self._by_name.get(name, ()):
                if rec["query"] == query:
                    return rec["snippets"]
        return None

    def list_for_name(self, name: str) -> list[dict]:
        """Return cached records for name, newest first."""
        with self._lock:
            items = list(self._by_name.get(name, ()))
        items.sort(key=lambda e: e.get("fetched_at") or "", reverse=True)
        return items

    def has_query(self, name: str, query: str) -> bool:
        return self.get(name, query) is not None

    def put(self, name: str, query: str, snippets: str, fetched_at: str = "") -> None:
        ts = fetched_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        rec = {"name": name, "query": query, "snippets": snippets, "fetched_at": ts}
        with self._lock:
            self._upsert_locked(rec)

    def flush(self) -> None:
        """Atomically persist the compacted cache (max_per_name enforced)."""
        with self._lock:
            rows: list[dict] = []
            for name in sorted(self._by_name):
                for rec in self._by_name[name]:
                    rows.append(rec)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".jsonl.tmp")
            with tmp.open("w", encoding="utf-8", newline="\n") as f:
                for rec in rows:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            tmp.replace(self.path)

    def __len__(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._by_name.values())


def fetch_or_cache(
    cache: SearxCache,
    client: httpx.Client,
    url: str,
    name: str,
    query: str,
    limit: int,
    language: str,
    delay: float,
    engines: str = "",
    force_refresh: bool = False,
) -> str:
    """Fetch snippets from SearXNG (or cache unless force_refresh is True)."""
    if not force_refresh:
        cached = cache.get(name, query)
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
    text = snippets or ""
    cache.put(name, query, text)
    return text


class SearxPrefetcher:
    """Background worker that fetches SearXNG results while Phase A runs."""

    def __init__(
        self,
        cache: SearxCache,
        searx_url: str,
        limit: int = 3,
        language: str = "en",
        delay: float = 0.8,
        engines: str = "",
        on_done: Callable[[str, str, str, str], None] | None = None,
    ):
        self.cache = cache
        self.searx_url = searx_url.rstrip("/")
        self.limit = limit
        self.language = language
        self.delay = delay
        self.engines = engines
        self.on_done = on_done

        self._queue: queue.Queue[tuple[str, str, bool] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._results: dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()
        self.aborted_connect = False

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="searx-prefetch", daemon=True)
        self._thread.start()

    def submit(self, name: str, query: str, force_refresh: bool = False) -> None:
        self._queue.put((name, query, force_refresh))

    def get_result(self, name: str, query: str) -> str | None:
        with self._lock:
            return self._results.get((name, query))

    def stop_and_wait(self) -> None:
        if self._thread is None:
            return
        self._queue.put(None)
        self._thread.join()
        self._thread = None
        self.cache.flush()

    def _run(self) -> None:
        consecutive_fails = 0
        with httpx.Client(headers={"Accept": "application/json"}) as client:
            while True:
                item = self._queue.get()
                if item is None:
                    self._queue.task_done()
                    break
                name, query, force_refresh = item
                if self.aborted_connect:
                    self._queue.task_done()
                    continue
                try:
                    raw = fetch_or_cache(
                        cache=self.cache,
                        client=client,
                        url=self.searx_url,
                        name=name,
                        query=query,
                        limit=self.limit,
                        language=self.language,
                        delay=self.delay,
                        engines=self.engines,
                        force_refresh=force_refresh,
                    )
                    cleaned = clean_snippets(raw, name, searx_lang=self.language)
                    if cleaned:
                        consecutive_fails = 0
                    else:
                        consecutive_fails += 1
                    with self._lock:
                        self._results[(name, query)] = cleaned
                    if self.on_done is not None:
                        self.on_done(name, query, cleaned, "")
                    if consecutive_fails >= 5:
                        self.aborted_connect = True
                except httpx.ConnectError:
                    self.aborted_connect = True
                    if self.on_done is not None:
                        self.on_done(name, query, "", "connect_error")
                except Exception as exc:
                    if self.on_done is not None:
                        self.on_done(name, query, "", str(exc))
                finally:
                    self._queue.task_done()
