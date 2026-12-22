#!/usr/bin/env python3
"""Step 04: AI package tagging via LM Studio + unified A/B SearXNG prefetch pipeline.

- Phase A: Run pending batches with allow_search=True (including cached_search when available).
  Any non-empty search_query is queued into search_queue and prefetched in the background
  while Phase A continues executing remaining batches.
- Phase B: Wait for background prefetch, attach cleaned search_context, and run LLM with
  allow_search=False to finalize ordered tags.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import httpx

from common import (
    CONFIG_DIR,
    DEFAULT_CATALOG,
    DEFAULT_DISTRO,
    ROOT_DIR,
    SEARX_CACHE_FILE,
    clone_db,
    connect_db,
    load_toml,
    resolve_catalog_paths,
)
from llm_client import build_headers, ensure_model_loaded, load_lmstudio_config
from llm_pipeline.phase_runner import map_results_by_key, run_batches_parallel
from llm_pipeline.prompt_cfg import build_user_text, load_prompt_config
from llm_pipeline.searx_prefetch import (
    SearxCache,
    SearxPrefetcher,
    clean_snippets,
    normalize_query,
)

DB_03_AUTO_TAGGED = resolve_catalog_paths().db_03_auto_tagged
DB_04_AI_TAGGED = resolve_catalog_paths().db_04_ai_tagged
AI_CACHE_FILE = resolve_catalog_paths().ai_cache_file
DEFAULT_PROMPT_CONFIG = CONFIG_DIR / "ai_tag" / "default.toml"
DEFAULT_TAXONOMY = CONFIG_DIR / "taxonomy.toml"

SEARCH_QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS search_queue (
    name         TEXT NOT NULL,
    repo_id      TEXT NOT NULL,
    query        TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'need_search',
    snippets     TEXT NOT NULL DEFAULT '',
    fetched_at   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (name, repo_id)
);
"""


def ensure_db(rebuild: bool = False) -> sqlite3.Connection:
    need_clone = (
        rebuild
        or not DB_04_AI_TAGGED.exists()
        or (
            DB_03_AUTO_TAGGED.exists()
            and DB_03_AUTO_TAGGED.stat().st_mtime > DB_04_AI_TAGGED.stat().st_mtime
        )
    )
    if need_clone:
        conn = clone_db(DB_03_AUTO_TAGGED, DB_04_AI_TAGGED)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(packages)").fetchall()}
        if "ai_status" not in cols:
            conn.execute("ALTER TABLE packages ADD COLUMN ai_status TEXT NOT NULL DEFAULT ''")
        if "ai_model" not in cols:
            conn.execute("ALTER TABLE packages ADD COLUMN ai_model TEXT NOT NULL DEFAULT ''")
        if "note" not in cols:
            conn.execute("ALTER TABLE packages ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "UPDATE packages SET ai_status = 'pending' WHERE route IN ('ai', 'auto') AND ai_status = ''"
        )
        conn.executescript(SEARCH_QUEUE_SCHEMA)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_packages_ai_status ON packages(ai_status)")
        conn.commit()
        hydrate_from_jsonl(conn)
        return conn

    conn = connect_db(DB_04_AI_TAGGED)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(packages)").fetchall()}
    if "note" not in cols:
        conn.execute("ALTER TABLE packages ADD COLUMN note TEXT NOT NULL DEFAULT ''")
    conn.executescript(SEARCH_QUEUE_SCHEMA)
    conn.execute(
        "UPDATE packages SET ai_status = 'pending' WHERE route IN ('ai', 'auto') AND ai_status = ''"
    )
    conn.commit()
    return conn


def hydrate_from_jsonl(conn: sqlite3.Connection) -> None:
    if not AI_CACHE_FILE.exists():
        return
    rows = []
    with AI_CACHE_FILE.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            name = item.get("name") or item.get("pkg", "")
            if not name:
                continue
            rows.append(
                {
                    "tags": item.get("tags", ""),
                    "ai_status": item["ai_status"],
                    "ai_model": item.get("ai_model", ""),
                    "pkg": name,
                    "repo_id": item.get("repo_id", ""),
                    "desc_hash": item["desc_hash"],
                }
            )
    if not rows:
        return
    with conn:
        cur = conn.executemany(
            """
            UPDATE packages
            SET
                tags = CASE
                    WHEN :ai_status = 'need_search' THEN tags
                    WHEN :ai_status = 'ai_dropped' THEN ''
                    WHEN :tags != '' THEN :tags
                    ELSE tags
                END,
                tag_source = CASE
                    WHEN :ai_status IN ('done', 'ai_dropped') THEN
                        CASE WHEN route = 'auto' THEN 'auto+ai' ELSE 'ai' END
                    ELSE tag_source
                END,
                ai_status = :ai_status,
                ai_model = :ai_model
            WHERE pkg = :pkg
              AND (:repo_id = '' OR repo_id = :repo_id)
              AND desc_hash = :desc_hash
              AND route IN ('ai', 'auto')
            """,
            rows,
        )
    print(f"Hydrate AI cache: matched {cur.rowcount} packages from {AI_CACHE_FILE.name}")


def dump_to_jsonl(conn: sqlite3.Connection) -> None:
    AI_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    ai_rows = conn.execute(
        """
        SELECT pkg, repo_id, desc_hash, ai_status, tags, ai_model
        FROM packages
        WHERE route IN ('ai', 'auto') AND ai_status IN ('done', 'ai_dropped', 'need_search')
        ORDER BY pkg, repo_id
        """
    ).fetchall()
    tmp_ai = AI_CACHE_FILE.with_suffix(".jsonl.tmp")
    with tmp_ai.open("w", encoding="utf-8", newline="\n") as f:
        for r in ai_rows:
            f.write(
                json.dumps(
                    {
                        "name": r["pkg"],
                        "repo_id": r["repo_id"],
                        "desc_hash": r["desc_hash"],
                        "ai_status": r["ai_status"],
                        "tags": r["tags"],
                        "ai_model": r["ai_model"],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    tmp_ai.replace(AI_CACHE_FILE)
    print(f"Dumped {len(ai_rows)} AI tag records -> {AI_CACHE_FILE.name}")


def build_json_schema(valid_tags: list[str], allow_search: bool, allow_drop: bool = True) -> dict:
    item_props: dict = {
        "name": {"type": "string"},
        "repo_id": {"type": "string"},
        "tags": {
            "type": "array",
            "items": {"type": "string", "enum": valid_tags},
            "minItems": 0 if (allow_drop or allow_search) else 1,
            "maxItems": 10,
        },
    }
    required = ["name", "repo_id", "tags"]
    if allow_drop:
        item_props["drop"] = {"type": "boolean"}
        required.append("drop")
    if allow_search:
        item_props["search_query"] = {"type": "string"}
        required.append("search_query")
    return {
        "name": "package_tagging_batch",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": item_props,
                        "required": required,
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["results"],
            "additionalProperties": False,
        },
    }


def build_system_prompt(
    cfg: dict,
    taxonomy_tags: dict[str, str],
    scope: str,
    allow_search: bool,
    allow_drop: bool = True,
) -> str:
    tag_lines = "\n".join(f"- {k}: {v}" for k, v in taxonomy_tags.items())
    role = cfg.get("system_role") or "You classify Linux packages for a ranked tag-based search engine."
    if scope == "auto":
        role += "\nReview packages that already have heuristic seed_tags: keep accurate seeds, add missing tags, and reorder by importance."
    drop_rule = (
        "- Set `drop: true` (and `tags: []`) ONLY for internal runtime libraries, obsolete stubs, or low-value sub-packages."
        if allow_drop
        else "- KEEP every package (`drop` is disabled). Assign at least 1 relevant tag."
    )
    search_rule = (
        "- `search_query`: leave \"\" if you already know the package or if `cached_search` is sufficient. "
        "Return a 3-8 word ENGLISH query to fetch new facts (or repeat a cached query verbatim to force refresh)."
        if allow_search
        else "- `search_context` snippets are provided. Decide the final ordered `tags` now."
    )
    lines = [
        role,
        "Allowed tags (exact keys only):",
        tag_lines,
        "",
        "Rules:",
        *[f"- {g}" for g in cfg.get("guidelines", [])],
        drop_rule,
        search_rule,
        "Output strict JSON matching the schema.",
    ]
    return "\n".join(lines)


def _format_tag_shot(shot: dict, include_search: bool, include_context: bool) -> str:
    inp: dict = {
        "name": shot.get("name") or shot.get("pkg", ""),
        "repo_id": shot.get("repo_id", "void"),
        "desc": shot.get("desc", ""),
        "note": shot.get("note", ""),
    }
    if shot.get("tags"):
        inp["seed_tags"] = [t.strip() for t in str(shot["tags"]).split(",") if t.strip()]
    if shot.get("cached_search"):
        inp["cached_search"] = shot["cached_search"]
    if include_context and shot.get("search_context"):
        inp["search_context"] = shot["search_context"]
    out: dict = {
        "name": inp["name"],
        "repo_id": inp["repo_id"],
        "tags": shot.get("out_tags", []),
        "drop": bool(shot.get("out_drop", False)),
    }
    if include_search:
        out["search_query"] = shot.get("out_search_query", "")
    return json.dumps({"input": inp, "output": out}, ensure_ascii=False)


def call_lmstudio_batch(
    client: httpx.Client,
    base_url: str,
    model: str,
    system_prompt: str,
    user_text: str,
    schema: dict,
    timeout: float,
    reasoning_effort: str = "",
) -> list[dict]:
    payload: dict = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
        "response_format": {"type": "json_schema", "json_schema": schema},
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    resp = client.post(f"{base_url}/v1/chat/completions", json=payload, timeout=timeout)
    if resp.is_error:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:500]}")
    text = resp.json()["choices"][0]["message"]["content"].strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    return json.loads(text).get("results", [])


def apply_batch_results(
    conn: sqlite3.Connection,
    batch_items: list[dict],
    raw_results: object,
    valid_tags_set: set[str],
    model: str,
    allow_search: bool,
    allow_drop: bool,
    cache: SearxCache,
    prefetcher: SearxPrefetcher | None,
) -> dict[str, int]:
    stats = {"done": 0, "dropped": 0, "need_search": 0, "invalid": 0}
    mapped = map_results_by_key(batch_items, raw_results, name_field="name")
    updates = []
    search_rows = []

    for it in batch_items:
        name = it["name"]
        repo_id = it["repo_id"]
        res = mapped.get((name, repo_id))
        if res is None:
            stats["invalid"] += 1
            continue

        if allow_search:
            norm_q = normalize_query(str(res.get("search_query") or ""))
            if norm_q:
                force_refresh = cache.has_query(name, norm_q)
                search_rows.append((name, repo_id, norm_q, "need_search"))
                updates.append(
                    {"tags": "", "ai_status": "need_search", "ai_model": model, "pkg": name, "repo_id": repo_id}
                )
                if prefetcher is not None:
                    prefetcher.submit(name, norm_q, force_refresh=force_refresh)
                stats["need_search"] += 1
                continue

        if allow_drop and res.get("drop"):
            updates.append(
                {"tags": "", "ai_status": "ai_dropped", "ai_model": model, "pkg": name, "repo_id": repo_id}
            )
            stats["dropped"] += 1
            continue

        clean_tags = []
        seen = set()
        for t in res.get("tags", []):
            if t in valid_tags_set and t not in seen:
                seen.add(t)
                clean_tags.append(t)
        if not allow_drop and not clean_tags:
            stats["invalid"] += 1
            continue

        updates.append(
            {"tags": ",".join(clean_tags[:10]), "ai_status": "done", "ai_model": model, "pkg": name, "repo_id": repo_id}
        )
        stats["done"] += 1

    with conn:
        if updates:
            conn.executemany(
                """
                UPDATE packages
                SET
                    tags = CASE
                        WHEN :ai_status = 'need_search' THEN tags
                        WHEN :ai_status = 'ai_dropped' THEN ''
                        WHEN :tags != '' THEN :tags
                        ELSE tags
                    END,
                    tag_source = CASE
                        WHEN :ai_status IN ('done', 'ai_dropped') THEN
                            CASE WHEN route = 'auto' THEN 'auto+ai' ELSE 'ai' END
                        ELSE tag_source
                    END,
                    ai_status = :ai_status,
                    ai_model = :ai_model
                WHERE pkg = :pkg AND repo_id = :repo_id
                """,
                updates,
            )
        if search_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO search_queue (name, repo_id, query, status)
                VALUES (?, ?, ?, ?)
                """,
                search_rows,
            )
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="AI package tagging (A/B parallel + unified SearXNG prefetch)")
    parser.add_argument("--env", default=str(ROOT_DIR / "provider.env"))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--batch-size", type=int, default=0)
    parser.add_argument("--concurrency", type=int, default=0)
    parser.add_argument("--skip-search", action="store_true")
    parser.add_argument("--only-search", action="store_true")
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--scope", choices=("ai", "auto", "all"), default="ai")
    parser.add_argument("--distro", default=DEFAULT_DISTRO)
    parser.add_argument("--catalog", default=DEFAULT_CATALOG)
    parser.add_argument("--no-drop", action="store_true")
    parser.add_argument("--prompt-config", type=Path, default=None)
    parser.add_argument("--searx-delay", type=float, default=0.0)
    parser.add_argument("--searx-engines", default="")
    args = parser.parse_args()

    global DB_03_AUTO_TAGGED, DB_04_AI_TAGGED, AI_CACHE_FILE
    paths = resolve_catalog_paths(args.distro, args.catalog)
    DB_03_AUTO_TAGGED = paths.db_03_auto_tagged
    DB_04_AI_TAGGED = paths.db_04_ai_tagged
    AI_CACHE_FILE = paths.ai_cache_file
    allow_drop = not args.no_drop

    lm_cfg = load_lmstudio_config(
        Path(args.env),
        batch_size=args.batch_size,
        concurrency=args.concurrency,
    )
    base_url = lm_cfg.base_url
    model = lm_cfg.model
    api_key = lm_cfg.api_key
    reasoning_effort = lm_cfg.reasoning_effort
    autoload = lm_cfg.autoload
    ctx_len = lm_cfg.context_length
    concurrency = lm_cfg.concurrency
    batch_size = lm_cfg.batch_size
    search_batch_size = lm_cfg.search_batch_size
    timeout = lm_cfg.timeout
    searx_url = os.environ.get("SEARX_URL", "http://localhost:8888").rstrip("/")
    searx_lang = os.environ.get("SEARX_LANGUAGE", "en")
    searx_limit = int(os.environ.get("SEARX_LIMIT", "3"))
    searx_delay = args.searx_delay if args.searx_delay > 0 else float(os.environ.get("SEARX_DELAY", "0.8"))
    searx_engines = (args.searx_engines or os.environ.get("SEARX_ENGINES", "")).strip()
    scopes = ["ai", "auto"] if args.scope == "all" else [args.scope]

    if not base_url or not model:
        print("Missing LMSTUDIO_URL or LMSTUDIO_MODEL in provider.env!", file=sys.stderr)
        sys.exit(1)

    prompt_path = args.prompt_config or DEFAULT_PROMPT_CONFIG
    prompt_cfg = load_prompt_config(prompt_path, taxonomy_path=DEFAULT_TAXONOMY)
    taxonomy = load_toml("taxonomy.toml")["tags"]
    valid_tags = list(taxonomy.keys())
    valid_tags_set = set(valid_tags)
    shots = list(prompt_cfg.get("examples", []))

    conn = ensure_db(rebuild=args.rebuild)
    searx_cache = SearxCache(SEARX_CACHE_FILE)
    prefetcher: SearxPrefetcher | None = None
    if not args.skip_search:
        prefetcher = SearxPrefetcher(
            cache=searx_cache,
            searx_url=searx_url,
            limit=searx_limit,
            language=searx_lang,
            delay=searx_delay,
            engines=searx_engines,
        )

    limits = httpx.Limits(max_connections=concurrency + 2, max_keepalive_connections=concurrency + 2)
    try:
        with httpx.Client(headers=build_headers(api_key), limits=limits) as client:
            model = ensure_model_loaded(client, base_url, model, ctx_len, autoload)
            if prefetcher is not None:
                prefetcher.start()

            if not args.only_search:
                for scope in scopes:
                    sql = """
                        SELECT pkg, repo_id, short_desc, note, homepage, build_style, tags
                        FROM packages
                        WHERE route = ? AND ai_status = 'pending'
                        ORDER BY is_subpkg ASC, depends_ref_count DESC, pkg ASC, repo_id ASC
                    """
                    params: list = [scope]
                    if args.limit > 0:
                        sql += " LIMIT ?"
                        params.append(int(args.limit))
                    pending = conn.execute(sql, params).fetchall()
                    if not pending:
                        print(f"\n[Phase A - {scope}] No pending packages.")
                        continue

                    print(f"\n[Phase A - {scope}] Processing {len(pending)} packages (batch={batch_size}, concurrency={concurrency})")
                    batches_a: list[list[dict]] = []
                    for i in range(0, len(pending), batch_size):
                        chunk = []
                        for r in pending[i : i + batch_size]:
                            item: dict = {
                                "name": r["pkg"],
                                "repo_id": r["repo_id"],
                                "desc": r["short_desc"],
                                "note": r["note"],
                            }
                            if scope == "auto" and r["tags"]:
                                item["seed_tags"] = [t for t in r["tags"].split(",") if t]
                            cached = searx_cache.list_for_name(r["pkg"])
                            if cached:
                                item["cached_search"] = [
                                    {"query": c["query"], "snippets": clean_snippets(c["snippets"], r["pkg"], max_blocks=2, searx_lang=searx_lang)}
                                    for c in cached
                                ]
                            chunk.append(item)
                        batches_a.append(chunk)

                    sys_prompt = build_system_prompt(prompt_cfg, taxonomy, scope, allow_search=True, allow_drop=allow_drop)
                    schema = build_json_schema(valid_tags, allow_search=True, allow_drop=allow_drop)

                    run_batches_parallel(
                        batches=batches_a,
                        call_fn=lambda payload, sp=sys_prompt, sc=schema: call_lmstudio_batch(
                            client,
                            base_url,
                            model,
                            sp,
                            build_user_text(prompt_cfg, shots, payload, _format_tag_shot, allow_search=True),
                            sc,
                            timeout,
                            reasoning_effort,
                        ),
                        on_batch=lambda idx, total, payload, raw, dt: print(
                            f"  [PhaseA-{scope} {idx}/{total}] ({len(payload)} pkgs, {dt:.1f}s): "
                            + str(
                                apply_batch_results(
                                    conn, payload, raw, valid_tags_set, model,
                                    allow_search=True, allow_drop=allow_drop,
                                    cache=searx_cache, prefetcher=prefetcher,
                                )
                            ),
                            flush=True,
                        ),
                        concurrency=concurrency,
                        label=f"PhaseA-{scope}",
                    )

            if prefetcher is not None:
                t_wait = time.perf_counter()
                prefetcher.stop_and_wait()
                print(f"[SearxPrefetcher] drained in {time.perf_counter() - t_wait:.1f}s (cache={len(searx_cache)})")

            if not args.skip_search:
                for scope in scopes:
                    rows_b = conn.execute(
                        """
                        SELECT p.pkg, p.repo_id, p.short_desc, p.note, p.tags, sq.query
                        FROM packages p
                        LEFT JOIN search_queue sq ON sq.name = p.pkg AND sq.repo_id = p.repo_id
                        WHERE p.route = ? AND p.ai_status = 'need_search'
                        ORDER BY p.pkg ASC, p.repo_id ASC
                        """,
                        (scope,),
                    ).fetchall()
                    if not rows_b:
                        print(f"\n[Phase B - {scope}] No packages waiting for search.")
                        continue

                    enriched: list[dict] = []
                    for r in rows_b:
                        q = (r["query"] or "").strip()
                        raw_snip = ""
                        if prefetcher is not None and q:
                            res_snip = prefetcher.get_result(r["pkg"], q)
                            if res_snip is not None:
                                raw_snip = res_snip
                        if not raw_snip and q:
                            raw_snip = clean_snippets(searx_cache.get(r["pkg"], q) or "", r["pkg"], searx_lang=searx_lang)
                        if not raw_snip:
                            continue
                        item_b: dict = {
                            "name": r["pkg"],
                            "repo_id": r["repo_id"],
                            "desc": r["short_desc"],
                            "note": r["note"],
                            "search_context": raw_snip,
                        }
                        if scope == "auto" and r["tags"]:
                            item_b["seed_tags"] = [t for t in r["tags"].split(",") if t]
                        enriched.append(item_b)

                    if not enriched:
                        print(f"\n[Phase B - {scope}] No snippets available.")
                        continue

                    print(f"\n[Phase B - {scope}] Finalizing {len(enriched)} packages with search_context")
                    batches_b = [enriched[i : i + search_batch_size] for i in range(0, len(enriched), search_batch_size)]
                    sys_prompt_b = build_system_prompt(prompt_cfg, taxonomy, scope, allow_search=False, allow_drop=allow_drop)
                    schema_b = build_json_schema(valid_tags, allow_search=False, allow_drop=allow_drop)

                    run_batches_parallel(
                        batches=batches_b,
                        call_fn=lambda payload, sp=sys_prompt_b, sc=schema_b: call_lmstudio_batch(
                            client,
                            base_url,
                            model,
                            sp,
                            build_user_text(prompt_cfg, shots, payload, _format_tag_shot, allow_search=False),
                            sc,
                            timeout,
                            lm_cfg.phase_b_reasoning_effort,
                        ),
                        on_batch=lambda idx, total, payload, raw, dt: print(
                            f"  [PhaseB-{scope} {idx}/{total}] ({len(payload)} pkgs, {dt:.1f}s): "
                            + str(
                                apply_batch_results(
                                    conn, payload, raw, valid_tags_set, model,
                                    allow_search=False, allow_drop=allow_drop,
                                    cache=searx_cache, prefetcher=None,
                                )
                            ),
                            flush=True,
                        ),
                        concurrency=concurrency,
                        label=f"PhaseB-{scope}",
                    )
    except KeyboardInterrupt:
        print("Stopped safely via Ctrl+C.")
    finally:
        if prefetcher is not None:
            prefetcher.stop_and_wait()
        searx_cache.flush()
        dump_to_jsonl(conn)
        conn.close()


if __name__ == "__main__":
    main()
