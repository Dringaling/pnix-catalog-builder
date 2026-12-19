import argparse
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

import httpx

from common import (
    DEFAULT_CATALOG,
    DEFAULT_DISTRO,
    ROOT_DIR,
    SEARX_CACHE_FILE,
    clone_db,
    connect_db,
    load_toml,
    resolve_catalog_paths,
)

DB_03_AUTO_TAGGED = resolve_catalog_paths().db_03_auto_tagged
DB_04_AI_TAGGED = resolve_catalog_paths().db_04_ai_tagged
AI_CACHE_FILE = resolve_catalog_paths().ai_cache_file


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def ensure_db(rebuild: bool = False):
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
        conn.execute(
            "UPDATE packages SET ai_status = 'pending' WHERE route IN ('ai', 'auto') AND ai_status = ''"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS searx_cache (
                pkg        TEXT PRIMARY KEY,
                query      TEXT NOT NULL DEFAULT '',
                snippets   TEXT NOT NULL DEFAULT '',
                fetched_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_packages_ai_status ON packages(ai_status)")
        conn.commit()
        hydrate_from_jsonl(conn)
        return conn

    conn = connect_db(DB_04_AI_TAGGED)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS searx_cache (
            pkg        TEXT PRIMARY KEY,
            query      TEXT NOT NULL DEFAULT '',
            snippets   TEXT NOT NULL DEFAULT '',
            fetched_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "UPDATE packages SET ai_status = 'pending' WHERE route IN ('ai', 'auto') AND ai_status = ''"
    )
    conn.commit()
    return conn


def hydrate_from_jsonl(conn) -> None:
    if AI_CACHE_FILE.exists():
        rows = []
        with AI_CACHE_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                item = json.loads(line)
                rows.append(
                    {
                        "tags": item.get("tags", ""),
                        "ai_status": item["ai_status"],
                        "ai_model": item.get("ai_model", ""),
                        "pkg": item["pkg"],
                        "repo_id": item.get("repo_id", ""),
                        "desc_hash": item["desc_hash"],
                    }
                )
        restored = 0
        if rows:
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
                restored = cur.rowcount
        print(f"Hydrate AI cache: khớp {restored} gói từ {AI_CACHE_FILE.relative_to(ROOT_DIR)}")

    if SEARX_CACHE_FILE.exists():
        s_rows = []
        with SEARX_CACHE_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                item = json.loads(line)
                s_rows.append(
                    (
                        item["pkg"],
                        item.get("query", ""),
                        item.get("snippets", ""),
                        item.get("fetched_at", ""),
                    )
                )
        if s_rows:
            with conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO searx_cache (pkg, query, snippets, fetched_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    s_rows,
                )
        print(f"Hydrate SearX cache: nạp {len(s_rows)} mục từ {SEARX_CACHE_FILE.name}")


def dump_to_jsonl(conn) -> None:
    AI_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEARX_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)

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
                        "pkg": r["pkg"],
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

    # Merge searx_cache của DB hiện tại vào file searx_cache.jsonl dùng chung toàn cục
    merged_searx: dict[str, dict] = {}
    if SEARX_CACHE_FILE.exists():
        with SEARX_CACHE_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                item = json.loads(line)
                merged_searx[item["pkg"]] = item

    db_searx_rows = conn.execute(
        "SELECT pkg, query, snippets, fetched_at FROM searx_cache ORDER BY pkg"
    ).fetchall()
    for r in db_searx_rows:
        merged_searx[r["pkg"]] = {
            "pkg": r["pkg"],
            "query": r["query"],
            "snippets": r["snippets"],
            "fetched_at": r["fetched_at"],
        }

    tmp_searx = SEARX_CACHE_FILE.with_suffix(".jsonl.tmp")
    with tmp_searx.open("w", encoding="utf-8", newline="\n") as f:
        for pkg in sorted(merged_searx):
            f.write(json.dumps(merged_searx[pkg], ensure_ascii=False) + "\n")
    tmp_searx.replace(SEARX_CACHE_FILE)

    rel_ai = AI_CACHE_FILE.relative_to(ROOT_DIR) if AI_CACHE_FILE.is_relative_to(ROOT_DIR) else AI_CACHE_FILE
    rel_searx = SEARX_CACHE_FILE.relative_to(ROOT_DIR) if SEARX_CACHE_FILE.is_relative_to(ROOT_DIR) else SEARX_CACHE_FILE
    print(
        f"Đã dump cache: {len(ai_rows)} gói AI -> {rel_ai}, "
        f"{len(merged_searx)} searx (merged) -> {rel_searx}"
    )


def build_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def ensure_model_loaded(
    client: httpx.Client, base_url: str, model: str, ctx_len: int, autoload: bool
) -> str:
    try:
        resp = client.get(f"{base_url}/api/v1/models", timeout=10.0)
        resp.raise_for_status()
        models = resp.json().get("models", [])
    except Exception as exc:
        print(
            f"Lỗi kết nối tới LM Studio ({base_url}): {exc}\n"
            "Kiểm tra đã bật Server + 'Serve on Local Network' trên Windows chưa.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Tìm model đã nạp sẵn để dùng lại, tuyệt đối không gọi load đè
    for m in models:
        instances = m.get("loaded_instances") or []
        if not instances:
            continue
        inst_ids = [inst.get("id", "") for inst in instances]
        if m.get("key") == model or model in inst_ids:
            if len(instances) > 1:
                print(
                    f"Cảnh báo: '{model}' đang có {len(instances)} instance trên LM Studio "
                    f"({inst_ids}). Nên Eject bớt chỉ giữ 1 bản."
                )
            active_id = inst_ids[0] or model
            print(f"Đang dùng instance đã nạp sẵn: '{active_id}'")
            return active_id

    if not autoload:
        print(
            f"Model '{model}' chưa được nạp trên LM Studio (LMSTUDIO_AUTOLOAD=0).\n"
            "Hãy nạp 1 instance thủ công trên LM Studio UI trước khi chạy song song để tránh lỗi JIT race condition.",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"Chưa có instance nào, đang nạp 1 bản '{model}' (context={ctx_len})...")
    r = client.post(
        f"{base_url}/api/v1/models/load",
        json={"model": model, "context_length": ctx_len},
        timeout=120.0,
    )
    if r.is_error:
        print(f"Lỗi nạp model ({r.status_code}): {r.text[:300]}", file=sys.stderr)
        sys.exit(1)
    return r.json().get("instance_id") or model


def build_json_schema(valid_tags: list[str], allow_search: bool, allow_drop: bool = True) -> dict:
    item_props: dict = {
        "pkg": {"type": "string"},
        "repo_id": {"type": "string"},
        "tags": {
            "type": "array",
            "items": {"type": "string", "enum": valid_tags},
            "minItems": 0 if (allow_drop or allow_search) else 1,
            "maxItems": 10,
        },
    }
    required = ["pkg", "repo_id", "tags"]
    if allow_drop:
        item_props["drop"] = {"type": "boolean"}
        required.append("drop")
    if allow_search:
        item_props["need_search"] = {"type": "boolean"}
        required.append("need_search")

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


def build_system_prompt(taxonomy_tags: dict[str, str], allow_search: bool, allow_drop: bool = True) -> str:
    tag_lines = "\n".join(f"- {k}: {v}" for k, v in taxonomy_tags.items())
    extra_rule = (
        "- Set `need_search: true` ONLY if the package name and description are too vague/ambiguous to classify (set `tags: []`).\n"
        if allow_search
        else "- Web search snippets are provided. Decide the final ordered `tags` now.\n"
    )
    if allow_drop:
        drop_rule = (
            "- For every kept package (`drop: false`), assign ALL genuinely relevant tags (typically 3 to 8 tags; up to 10 for multi-purpose suites, fewer for single-purpose tools). Do NOT pad with weakly related tags.\n"
            "- Set `drop: true` (and `tags: []`) ONLY for internal runtime libraries, low-level dependencies, or obsolete stubs users never install manually.\n"
        )
        ex_suffix = ", drop: false"
    else:
        drop_rule = (
            "- KEEP every package (NEVER drop). Assign ALL genuinely relevant tags (typically 2 to 8 tags; at least 1 tag when `need_search` is false or omitted). Do NOT pad with weakly related tags.\n"
        )
        ex_suffix = ""
    return (
        "You classify Linux packages for a ranked tag-based search engine.\n"
        "Allowed tags (use ONLY exact keys from this list, NEVER repeat a tag within the same package):\n"
        f"{tag_lines}\n\n"
        "Tagging & Priority Ordering Rules:\n"
        "- Return one item per input package echoing the EXACT `pkg` and `repo_id` from input.\n"
        f"{drop_rule}"
        "- STRICT ORDERING (most important first, least important last) — search ranking depends on tag position:\n"
        "  1. Positions 1-2 (Core identity): the most specific tag(s) describing what the package primarily IS.\n"
        "  2. Positions 3-4 (Broader domain & interface/role): parent category and how it is used (e.g. `cli`, `tui`, `gui`, `daemon`, `viewer`, `player`).\n"
        "  3. Positions 5+ (Secondary capabilities): additional features, supported formats, or related workflows.\n"
        "- Keep all CLI tools, GUI/TUI apps, shells, compilers, drivers, codecs, daemons, and dev utilities.\n"
        f"{extra_rule}\n"
        "Examples (note the strict primary -> secondary ordering):\n"
        f'- git ("Git Tree History Storage Tool") -> tags: ["vcs", "dev", "cli", "sync", "net"]{ex_suffix}\n'
        f'- bash ("GNU Bourne Again Shell") -> tags: ["shell", "cli", "sys", "dev"]{ex_suffix}\n'
        f'- ffmpeg6 ("Decoding, encoding and streaming software") -> tags: ["video", "audio", "media", "codec", "cli", "record", "image"]{ex_suffix}\n'
        f'- mpv ("Video player based on MPlayer/mplayer2") -> tags: ["video", "player", "media", "gui", "audio", "cli"]{ex_suffix}\n'
        f'- ca-certificates ("Common CA certificates for SSL/TLS") -> tags: ["crypto", "security", "net", "sys"]{ex_suffix}\n'
        "Output strict JSON matching the schema."
    )


def build_auto_review_prompt(taxonomy_tags: dict[str, str], allow_search: bool, allow_drop: bool = True) -> str:
    tag_lines = "\n".join(f"- {k}: {v}" for k, v in taxonomy_tags.items())
    extra_rule = (
        "- Set `need_search: true` ONLY if the package is too vague to judge (keep `tags: []`).\n"
        if allow_search
        else "- Web search snippets are provided. Decide the final ordered `tags` now.\n"
    )
    drop_rule = (
        "- Set `drop: true` (and `tags: []`) ONLY when the package is genuinely low-value for manual installation: "
        "e.g. `*-devel` headers for obscure/internal low-level libraries (like X11 proto/internal glue), "
        "obsolete/transitional stubs, or internal sub-packages.\n"
        if allow_drop
        else "- KEEP every package (NEVER drop). Always return at least 1 relevant tag.\n"
    )
    return (
        "You review and enrich Linux packages that already received heuristic `seed_tags`.\n"
        "Allowed tags (use ONLY exact keys from this list, NEVER repeat a tag):\n"
        f"{tag_lines}\n\n"
        "Review & Enrichment Rules:\n"
        "- Return one item per input package echoing the EXACT `pkg` and `repo_id` from input.\n"
        "- `seed_tags` are verified baseline hints from naming rules. For kept packages, "
        "KEEP all accurate `seed_tags` (especially `devel`, `i18n`, `font`, `theme`, `ocr`), "
        "ADD missing domain/interface/role tags (typically 3 to 8 tags total), and REORDER from most important to least important:\n"
        "  1. Positions 1-2: Core identity / domain (what the package is about).\n"
        "  2. Positions 3-4: Parent category, interface/role, or `devel`/`i18n` qualifier.\n"
        "  3. Positions 5+: Secondary capabilities or related workflows.\n"
        f"{drop_rule}"
        "- KEEP `*-devel` headers for major frameworks/libs developers actively build against "
        "(e.g. openssl, sqlite, gtk, qt, sdl, curl, python, llvm), plus all user-facing fonts, themes, drivers, VM tools, editors, and app/OCR language packs.\n"
        "- NEVER add `vi` unless `vi` is already in `seed_tags` OR the package name/description explicitly mentions Vietnamese (e.g., `vi`, `viet`, `vietnamese`, `telex`, `vni`, `unikey`, `bamboo`). Non-English scripts like Arabic, Hebrew, CJK, or Cyrillic use `i18n`, NOT `vi`.\n"
        f"{extra_rule}\n"
        "Examples:\n"
        '- gtk+3-devel (seed_tags: ["dev", "devel"]) -> tags: ["toolkit", "devel", "dev", "gui", "desktop"]\n'
        '- openssl-devel (seed_tags: ["dev", "devel"]) -> tags: ["crypto", "security", "devel", "dev", "net"]\n'
        '- libreoffice-i18n-vi (seed_tags: ["i18n", "vi", "office"]) -> tags: ["office", "i18n", "vi", "doc", "gui"]\n'
        '- amiri-font (seed_tags: ["font"]) -> tags: ["font", "i18n", "text", "gui"]\n'
        "Output strict JSON matching the schema."
    )

def parse_llm_json(content: str) -> list[dict]:
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    data = json.loads(text)
    return data.get("results", [])


def call_lmstudio_batch(
    client: httpx.Client,
    base_url: str,
    model: str,
    system_prompt: str,
    schema: dict,
    batch_payload: list[dict],
    timeout: float,
    reasoning_effort: str = "",
) -> tuple[list[dict], float]:
    t0 = time.perf_counter()
    payload = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": "Classify these Void Linux packages:\n"
                + json.dumps(batch_payload, ensure_ascii=False, indent=1),
            },
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": schema,
        },
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    resp = client.post(
        f"{base_url}/v1/chat/completions",
        json=payload,
        timeout=timeout,
    )
    if resp.is_error:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:500]}")
    content = resp.json()["choices"][0]["message"]["content"]
    return parse_llm_json(content), time.perf_counter() - t0


def run_searx_search(cmd: str, pkg: str, limit: int) -> tuple[str, str | None]:
    query = f"{pkg} linux package"
    try:
        proc = subprocess.run(
            [cmd, query, str(limit)],
            capture_output=True,
            text=True,
            timeout=25,
        )
    except FileNotFoundError:
        print(f"Không tìm thấy lệnh '{cmd}' trong PATH!", file=sys.stderr)
        return query, None
    except subprocess.TimeoutExpired:
        print(f"  [searx] Timeout khi tìm '{pkg}'")
        return query, None

    if proc.returncode != 0:
        print(f"  [searx] Lỗi mã {proc.returncode} cho '{pkg}': {proc.stderr.strip()[:120]}")
        return query, None

    return query, proc.stdout.strip()[:1400]


def format_searx_results(results: list[dict], limit: int, max_chars: int = 1200) -> str:
    # Ưu tiên kết quả có snippet (content) lên trước, giữ nguyên thứ tự liên quan tương đối
    ordered = sorted(
        results,
        key=lambda r: 0 if str(r.get("content") or "").strip() else 1,
    )

    blocks: list[str] = []
    seen_titles: set[str] = set()

    for item in ordered:
        title = " ".join(str(item.get("title") or "").split())
        content = " ".join(str(item.get("content") or "").split())
        if not title and not content:
            continue

        norm_title = title.lower()
        if norm_title in seen_titles:
            continue
        seen_titles.add(norm_title)

        if len(content) > 360:
            content = content[:360].rsplit(" ", 1)[0] + "..."

        blocks.append(f"### {title}\n{content}" if content else f"### {title}")
        if len(blocks) >= limit:
            break

    text = "\n\n".join(blocks).strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rsplit(" ", 1)[0] + "..."


def query_searx_api(
    searx_client: httpx.Client,
    searx_url: str,
    query: str,
    limit: int,
    language: str,
    engines: str = "",
) -> tuple[str | None, list]:
    params = {
        "q": query,
        "format": "json",
        "language": language,
    }
    if engines:
        params["engines"] = engines
    resp = searx_client.get(f"{searx_url}/search", params=params, timeout=20.0)
    resp.raise_for_status()
    data = resp.json()

    results = data.get("results") or []
    unresponsive = data.get("unresponsive_engines") or []
    formatted = format_searx_results(results, limit=limit)
    return (formatted or None), unresponsive


def run_searx_search(
    searx_client: httpx.Client,
    searx_url: str,
    pkg: str,
    limit: int,
    language: str,
    engines: str = "",
) -> tuple[str, str | None]:
    queries = (f"{pkg} linux package", f"{pkg} software")
    for idx, query in enumerate(queries):
        try:
            snippets, unresponsive = query_searx_api(
                searx_client, searx_url, query, limit, language, engines=engines
            )
        except httpx.ConnectError:
            # Ném thẳng ra ngoài để dừng ngay Pha B nếu dịch vụ SearXNG chưa bật
            raise
        except Exception as exc:
            print(f"  [searx] Lỗi API ({query}): {exc}", file=sys.stderr)
            continue

        if snippets:
            return query, snippets

        if unresponsive and idx == len(queries) - 1:
            engines = ", ".join(
                str(u[0]) if isinstance(u, list) and u else str(u)
                for u in unresponsive[:4]
            )
            print(f"  [searx] Rỗng cho '{pkg}' (engine lỗi: {engines})")

    return queries[0], None


def get_or_fetch_snippets(
    conn,
    searx_client: httpx.Client,
    searx_url: str,
    pkg: str,
    limit: int,
    language: str,
    delay: float,
    engines: str = "",
) -> tuple[str | None, bool]:
    """Trả về (snippets, from_cache)."""
    row = conn.execute("SELECT snippets FROM searx_cache WHERE pkg = ?", (pkg,)).fetchone()
    if row is not None and row["snippets"].strip():
        return row["snippets"], True

    query, snippets = run_searx_search(
        searx_client, searx_url, pkg, limit, language, engines=engines
    )
    if delay > 0:
        time.sleep(delay)

    if not snippets:
        return None, False

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO searx_cache (pkg, query, snippets, fetched_at) VALUES (?, ?, ?, ?)",
            (pkg, query, snippets, now),
        )
    return snippets, False


def apply_batch_results(
    conn,
    results: list[dict],
    sent_keys: set[tuple[str, str]],
    valid_tags_set: set[str],
    model: str,
    allow_search: bool,
    allow_drop: bool = True,
) -> dict[str, int]:
    stats = {"done": 0, "dropped": 0, "need_search": 0, "invalid": 0}
    updates = []

    for item in results:
        pkg = item.get("pkg", "")
        repo_id = item.get("repo_id", "")
        key = (pkg, repo_id)
        if key not in sent_keys:
            stats["invalid"] += 1
            continue

        if allow_search and item.get("need_search"):
            updates.append(
                {
                    "tags": "",
                    "ai_status": "need_search",
                    "ai_model": model,
                    "pkg": pkg,
                    "repo_id": repo_id,
                }
            )
            stats["need_search"] += 1
            continue

        if allow_drop and item.get("drop"):
            updates.append(
                {
                    "tags": "",
                    "ai_status": "ai_dropped",
                    "ai_model": model,
                    "pkg": pkg,
                    "repo_id": repo_id,
                }
            )
            stats["dropped"] += 1
            continue

        clean_tags = []
        seen = set()
        for t in item.get("tags", []):
            if t in valid_tags_set and t not in seen:
                seen.add(t)
                clean_tags.append(t)

        if not allow_drop and not clean_tags:
            stats["invalid"] += 1
            continue

        updates.append(
            {
                "tags": ",".join(clean_tags[:10]),
                "ai_status": "done",
                "ai_model": model,
                "pkg": pkg,
                "repo_id": repo_id,
            }
        )
        stats["done"] += 1

    with conn:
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
    return stats


def run_batches_parallel(
    conn,
    client: httpx.Client,
    batches: list[list[dict]],
    base_url: str,
    model: str,
    sys_prompt: str,
    schema: dict,
    valid_tags_set: set[str],
    timeout: float,
    concurrency: int,
    allow_search: bool,
    label: str,
    reasoning_effort: str = "",
    allow_drop: bool = True,
) -> None:
    total_batches = len(batches)
    if total_batches == 0:
        return

    batch_iter = iter(enumerate(batches, start=1))
    in_flight: dict[Future, tuple[int, set[tuple[str, str]], int]] = {}

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        try:
            # Nạp tối đa `concurrency` batch vào đường ống cùng lúc
            for _ in range(min(concurrency, total_batches)):
                idx, payload = next(batch_iter)
                fut = pool.submit(
                    call_lmstudio_batch,
                    client, base_url, model, sys_prompt, schema, payload, timeout, reasoning_effort,
                )
                in_flight[fut] = (idx, {(p["pkg"], p["repo_id"]) for p in payload}, len(payload))

            while in_flight:
                done_futs, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    idx, sent_keys, n_pkgs = in_flight.pop(fut)
                    try:
                        results, dt = fut.result()
                        st = apply_batch_results(
                            conn,
                            results,
                            sent_keys,
                            valid_tags_set,
                            model,
                            allow_search=allow_search,
                            allow_drop=allow_drop,
                        )
                        extra = f" search={st['need_search']}" if allow_search else ""
                        invalid_s = f" invalid={st['invalid']}" if st["invalid"] else ""
                        print(
                            f"  [{label} {idx}/{total_batches}] ({n_pkgs} gói, {dt:.1f}s): "
                            f"done={st['done']} drop={st['dropped']}{extra}{invalid_s}",
                            flush=True,
                        )
                    except Exception as exc:
                        print(f"  [Lỗi {label} {idx}/{total_batches}] {exc}", file=sys.stderr, flush=True)

                    # Đẩy ngay batch kế tiếp để giữ đủ `concurrency` slot luôn bận
                    nxt = next(batch_iter, None)
                    if nxt is not None:
                        n_idx, n_payload = nxt
                        n_fut = pool.submit(
                            call_lmstudio_batch,
                            client, base_url, model, sys_prompt, schema, n_payload, timeout, reasoning_effort,
                        )
                        in_flight[n_fut] = (n_idx, {(p["pkg"], p["repo_id"]) for p in n_payload}, len(n_payload))
        except KeyboardInterrupt:
            print("\nĐang hủy các batch chờ và lưu kết quả đã hoàn thành...")
            for fut in in_flight:
                fut.cancel()
            raise


def main() -> None:
    parser = argparse.ArgumentParser(description="Gắn tags AI qua LM Studio + searx-search")
    parser.add_argument("--env", default=str(ROOT_DIR / "provider.env"), help="Đường dẫn file .env")
    parser.add_argument("--limit", type=int, default=0, help="Giới hạn số gói phiên này (0 = tất cả)")
    parser.add_argument("--batch-size", type=int, default=0, help="Ghi đè kích thước batch Pha A")
    parser.add_argument("--concurrency", type=int, default=0, help="Ghi đè số request song song")
    parser.add_argument("--skip-search", action="store_true", help="Bỏ qua Pha B (searx-search)")
    parser.add_argument("--only-search", action="store_true", help="Chỉ chạy Pha B cho các gói need_search")
    parser.add_argument("--rebuild", action="store_true", help="Tạo lại 04_ai_tagged.db từ 03 và nạp cache")
    parser.add_argument(
        "--scope",
        choices=("ai", "auto", "all"),
        default="ai",
        help="Phạm vi chạy: ai (mặc định), auto (lọc & bổ sung gói auto-tag), hoặc all",
    )
    parser.add_argument(
        "--distro",
        default=DEFAULT_DISTRO,
        help=f"Tên distro (mặc định: {DEFAULT_DISTRO})",
    )
    parser.add_argument(
        "--catalog",
        default=DEFAULT_CATALOG,
        help=f"Tên catalog cần xử lý (mặc định: {DEFAULT_CATALOG} -> build/<distro>/<catalog>/)",
    )
    parser.add_argument(
        "--no-drop",
        action="store_true",
        help="Không cho AI drop gói (ép gắn tối thiểu 1 tag cho mọi gói, hợp cho void-community)",
    )
    parser.add_argument(
        "--searx-delay",
        type=float,
        default=0.0,
        help="Ghi đè SEARX_DELAY (giây) giữa các lượt tìm kiếm SearXNG",
    )
    parser.add_argument(
        "--searx-engines",
        default="",
        help="Ghi đè SEARX_ENGINES (danh sách engine cách nhau bởi dấu phẩy)",
    )
    args = parser.parse_args()

    global DB_03_AUTO_TAGGED, DB_04_AI_TAGGED, AI_CACHE_FILE, SEARX_CACHE_FILE
    paths = resolve_catalog_paths(args.distro, args.catalog)
    DB_03_AUTO_TAGGED = paths.db_03_auto_tagged
    DB_04_AI_TAGGED = paths.db_04_ai_tagged
    AI_CACHE_FILE = paths.ai_cache_file
    SEARX_CACHE_FILE = paths.searx_cache_file
    allow_drop = not args.no_drop

    load_env_file(Path(args.env))

    base_url = os.environ.get("LMSTUDIO_URL", "").rstrip("/")
    model = os.environ.get("LMSTUDIO_MODEL", "")
    api_key = os.environ.get("LMSTUDIO_API_KEY", "")
    reasoning_effort = os.environ.get("LMSTUDIO_REASONING_EFFORT", "").strip()
    autoload = os.environ.get("LMSTUDIO_AUTOLOAD", "0") == "1"
    ctx_len = int(os.environ.get("LMSTUDIO_CONTEXT_LENGTH", "8192"))
    concurrency = max(1, args.concurrency or int(os.environ.get("LMSTUDIO_CONCURRENCY", "2")))
    batch_size = args.batch_size or int(os.environ.get("LMSTUDIO_BATCH_SIZE", "8"))
    search_batch_size = int(os.environ.get("LMSTUDIO_SEARCH_BATCH_SIZE", "4"))
    timeout = float(os.environ.get("LMSTUDIO_TIMEOUT", "180"))
    searx_url = os.environ.get("SEARX_URL", "http://localhost:8888").rstrip("/")
    searx_lang = os.environ.get("SEARX_LANGUAGE", "en")
    searx_limit = int(os.environ.get("SEARX_LIMIT", "3"))
    searx_delay = args.searx_delay if args.searx_delay > 0 else float(os.environ.get("SEARX_DELAY", "0.8"))
    searx_engines = (args.searx_engines or os.environ.get("SEARX_ENGINES", "")).strip()
    scopes = ["ai", "auto"] if args.scope == "all" else [args.scope]

    if not base_url or not model:
        print("Thiếu LMSTUDIO_URL hoặc LMSTUDIO_MODEL trong provider.env!", file=sys.stderr)
        sys.exit(1)

    taxonomy = load_toml("taxonomy.toml")["tags"]
    valid_tags = list(taxonomy.keys())
    valid_tags_set = set(valid_tags)

    conn = ensure_db(rebuild=args.rebuild)

    limits = httpx.Limits(
        max_connections=concurrency + 2,
        max_keepalive_connections=concurrency + 2,
    )

    try:
        with httpx.Client(headers=build_headers(api_key), limits=limits) as client:
            model = ensure_model_loaded(client, base_url, model, ctx_len, autoload)

            # ==================== PHA A: GẮN TAG / REVIEW ====================
            if not args.only_search:
                for scope in scopes:
                    sql = """
                        SELECT pkg, repo_id, short_desc, homepage, build_style, tags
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
                        print(f"\n[Pha A - {scope}] Không còn gói pending.")
                        continue

                    print(
                        f"\n[Pha A - {scope}] Cần xử lý {len(pending)} gói "
                        f"(batch={batch_size}, concurrency={concurrency}, model={model}, allow_drop={allow_drop})"
                    )

                    batches_a = []
                    for i in range(0, len(pending), batch_size):
                        chunk = []
                        for r in pending[i : i + batch_size]:
                            entry = {
                                "pkg": r["pkg"],
                                "repo_id": r["repo_id"],
                                "desc": r["short_desc"],
                                "homepage": r["homepage"],
                                "build_style": r["build_style"],
                            }
                            if scope == "auto" and r["tags"]:
                                entry["seed_tags"] = [
                                    t for t in r["tags"].split(",") if t
                                ]
                            chunk.append(entry)
                        batches_a.append(chunk)

                    prompt_fn = (
                        build_auto_review_prompt
                        if scope == "auto"
                        else build_system_prompt
                    )
                    run_batches_parallel(
                        conn=conn,
                        client=client,
                        batches=batches_a,
                        base_url=base_url,
                        model=model,
                        sys_prompt=prompt_fn(taxonomy, allow_search=True, allow_drop=allow_drop),
                        schema=build_json_schema(valid_tags, allow_search=True, allow_drop=allow_drop),
                        valid_tags_set=valid_tags_set,
                        timeout=timeout,
                        concurrency=concurrency,
                        allow_search=True,
                        label=f"Batch-{scope}",
                        reasoning_effort=reasoning_effort,
                        allow_drop=allow_drop,
                    )

            # --- PHA B: Chạy searx-search nội bộ rồi gửi LM Studio song song ---
            if not args.skip_search:
                for scope in scopes:
                    sql_b = """
                        SELECT pkg, repo_id, short_desc, homepage, tags
                        FROM packages
                        WHERE route = ? AND ai_status = 'need_search'
                        ORDER BY pkg ASC, repo_id ASC
                    """
                    params_b: list = [scope]
                    if args.limit > 0:
                        sql_b += " LIMIT ?"
                        params_b.append(int(args.limit))
                    need_search_rows = conn.execute(sql_b, params_b).fetchall()

                    if not need_search_rows:
                        print(f"\n[Pha B - {scope}] Không có gói nào đang chờ search.")
                        continue

                    print(
                        f"\n[Pha B - {scope}] Có {len(need_search_rows)} gói cần tra cứu qua {searx_url}"
                    )
                    enriched: list[dict] = []
                    consecutive_fails = 0
                    total_s = len(need_search_rows)

                    with httpx.Client(headers={"Accept": "application/json"}) as searx_client:
                        for idx, r in enumerate(need_search_rows, start=1):
                            try:
                                snippets, from_cache = get_or_fetch_snippets(
                                    conn,
                                    searx_client,
                                    searx_url,
                                    r["pkg"],
                                    searx_limit,
                                    searx_lang,
                                    searx_delay,
                                    engines=searx_engines,
                                )
                            except httpx.ConnectError:
                                print(
                                    f"  [searx] Không kết nối được tới {searx_url}. "
                                    "Kiểm tra dịch vụ SearXNG local đã chạy chưa.",
                                    file=sys.stderr,
                                )
                                break

                            if not snippets:
                                consecutive_fails += 1
                                print(
                                    f"  [searx {idx}/{total_s}] {r['pkg']} -> trống/lỗi ({consecutive_fails})"
                                )
                                if consecutive_fails >= 5:
                                    print(
                                        "  [searx] Lỗi/rỗng 5 lần liên tiếp, dừng thu thập để tránh rate-limit."
                                    )
                                    break
                                continue

                            consecutive_fails = 0
                            src = "cache" if from_cache else "live"
                            print(
                                f"  [searx {idx}/{total_s}] {r['pkg']} -> {len(snippets)} ký tự ({src})"
                            )
                            entry: dict = {
                                "pkg": r["pkg"],
                                "repo_id": r["repo_id"],
                                "desc": r["short_desc"],
                                "homepage": r["homepage"],
                                "web_snippets": snippets,
                            }
                            if scope == "auto" and r["tags"]:
                                entry["seed_tags"] = [
                                    t for t in r["tags"].split(",") if t
                                ]
                            enriched.append(entry)

                    if not enriched:
                        continue

                    batches_b = [
                        enriched[i : i + search_batch_size]
                        for i in range(0, len(enriched), search_batch_size)
                    ]
                    prompt_fn = (
                        build_auto_review_prompt
                        if scope == "auto"
                        else build_system_prompt
                    )
                    run_batches_parallel(
                        conn=conn,
                        client=client,
                        batches=batches_b,
                        base_url=base_url,
                        model=model,
                        sys_prompt=prompt_fn(taxonomy, allow_search=False, allow_drop=allow_drop),
                        schema=build_json_schema(valid_tags, allow_search=False, allow_drop=allow_drop),
                        valid_tags_set=valid_tags_set,
                        timeout=timeout,
                        concurrency=concurrency,
                        allow_search=False,
                        label=f"Search-{scope}",
                        reasoning_effort=reasoning_effort,
                        allow_drop=allow_drop,
                    )
    except KeyboardInterrupt:
        print("Đã dừng an toàn bằng Ctrl+C.")
    finally:
        dump_to_jsonl(conn)
        conn.close()


if __name__ == "__main__":
    main()
