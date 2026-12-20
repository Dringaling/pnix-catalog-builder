#!/usr/bin/env python3
"""Bước 06: Sinh overlay desc + note đa ngôn ngữ bằng LM Studio (+ SearXNG tuỳ chọn).

Đầu ra: dist/<distro>/<lang>/<distro>-desc-override.tsv (scope, name, desc, note).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import httpx  # noqa: E402

from common import (  # noqa: E402
    DEFAULT_DISTRO,
    DEFAULT_LANG,
    INPUT_DIR,
    ROOT_DIR,
    resolve_overlay_paths,
)
from llm_client import build_headers, chat_json, ensure_model_loaded, load_env_file  # noqa: E402
import fewshot  # noqa: E402
import prompt  # noqa: E402
import searx  # noqa: E402
import store  # noqa: E402
import validate  # noqa: E402

MAX_ATTEMPTS = 3


def process_batch(ctx: dict, repo_id: str, batch: list[dict]) -> dict[str, tuple[str, str] | str]:
    """Trả về {pkg: (desc, note)} hoặc {pkg: 'lý do lỗi'}."""
    cfg = ctx["cfg"]
    payload = [{"pkg": r["name"], "desc": r["src_desc"], "tags": r["tags"]} for r in batch]
    tags = {t for r in batch for t in r["tags"].split(",") if t}
    shots = fewshot.select_shots(ctx["pool"], tags, ctx["shot_limit"])
    allow_search = ctx["search"]

    def call(items: list[dict], allow: bool) -> dict[str, dict]:
        data = chat_json(
            ctx["client"],
            ctx["base_url"],
            ctx["model"],
            prompt.build_system_prompt(cfg, allow),
            prompt.build_user_text(cfg, shots, items),
            prompt.build_schema(),
            ctx["timeout"],
            ctx["reasoning"],
        )
        return {str(r.get("pkg", "")): r for r in data.get("results", [])}

    try:
        results = call(payload, allow_search)
    except Exception as exc:  # noqa: BLE001
        return {r["name"]: f"LLM lỗi: {exc}" for r in batch}

    if allow_search and not ctx["searx_down"].is_set():
        extra: list[dict] = []
        for item in payload:
            q = searx.normalize_query(str(results.get(item["pkg"], {}).get("search_query", "")))
            if not q:
                continue
            try:
                snippets = searx.search_context(
                    ctx["searx_cache"], ctx["searx_client"], ctx["searx_url"], q,
                    ctx["searx_limit"], ctx["searx_lang"], ctx["searx_delay"], ctx["searx_engines"],
                )
            except httpx.ConnectError:
                ctx["searx_down"].set()
                print("Cảnh báo: SearXNG không kết nối được, bỏ qua tra cứu.", file=sys.stderr)
                break
            if snippets:
                extra.append({**item, "search_context": snippets})
        if extra:
            try:
                results.update(call(extra, False))
            except Exception:  # noqa: BLE001
                pass  # giữ kết quả lượt đầu

    out: dict[str, tuple[str, str] | str] = {}
    for r in batch:
        entry = results.get(r["name"])
        if entry is None:
            out[r["name"]] = "thiếu trong phản hồi"
            continue
        try:
            out[r["name"]] = validate.validate_entry(entry, cfg)
        except ValueError as exc:
            out[r["name"]] = str(exc)
    return out


def sync_inputs(distro: str, catalogs: list[str], profiles_dir: Path) -> None:
    (INPUT_DIR / distro).mkdir(parents=True, exist_ok=True)
    for cat in catalogs:
        src = profiles_dir / f"{cat}.tsv"
        if src.exists():
            shutil.copy2(src, INPUT_DIR / distro / f"{cat}.tsv")
        elif not (INPUT_DIR / distro / f"{cat}.tsv").exists():
            raise SystemExit(f"Thiếu catalog {src}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--distro", default=DEFAULT_DISTRO)
    ap.add_argument("--lang", default=DEFAULT_LANG, help="Mã ngôn ngữ (vi). Cần config/overlay_desc/<lang>.toml")
    ap.add_argument("--catalog", action="append", help="Lặp lại để chọn catalog (mặc định official + community)")
    ap.add_argument("--limit", type=int, default=0, help="Chỉ xử lý N gói pending (smoke test)")
    ap.add_argument("--batch-size", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=0)
    ap.add_argument("--shots", type=int, default=30)
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--no-search", action="store_true")
    ap.add_argument("--export-only", action="store_true")
    ap.add_argument("--no-sync-input", action="store_true")
    args = ap.parse_args()

    paths = resolve_overlay_paths(args.distro, args.lang)
    cfg = prompt.load_lang_config(paths.config_toml, args.lang)
    catalogs = args.catalog or [f"{args.distro}-official", f"{args.distro}-community"]

    if not args.no_sync_input:
        sync_inputs(args.distro, catalogs, paths.profiles_dir)

    override = fewshot.read_override(paths.override_file)
    override_keys = {(r["scope"], r["name"]) for r in override}
    conn = store.connect(paths.db_file)
    src_by_name: dict[str, dict] = {}
    for cat in catalogs:
        rows = store.read_catalog_tsv(INPUT_DIR / args.distro / f"{cat}.tsv")
        store.sync_items(conn, args.distro, cat, rows, override_keys)
        for r in rows:
            src_by_name.setdefault(r["pkg"], {"src_desc": r["desc"], "tags": r["tags"]})
    restored = store.hydrate_from_jsonl(conn, paths.cache_file)
    print(f"Hydrate cache: khôi phục {restored} mục từ {paths.cache_file.name}")

    if args.retry_failed:
        with conn:
            conn.execute("UPDATE items SET status='pending', attempts=0 WHERE status='failed'")

    if not args.export_only:
        run_llm(args, cfg, conn, paths, override, src_by_name)

    n_cache = store.dump_jsonl(conn, paths.cache_file)
    n_out = store.export_tsv(conn, override, paths.dist_file, args.distro)
    stats = dict(conn.execute("SELECT status, COUNT(*) FROM items GROUP BY status").fetchall())
    print(f"Cache {n_cache} dòng; xuất {n_out} dòng -> {paths.dist_file}")
    print(f"Thống kê: {stats}")


def run_llm(args, cfg, conn, paths, override, src_by_name) -> None:
    load_env_file(ROOT_DIR / "provider.env")
    base_url = os.environ.get("LMSTUDIO_URL", "").rstrip("/")
    model = os.environ.get("LMSTUDIO_OVERLAY_MODEL", "") or os.environ.get("LMSTUDIO_MODEL", "")
    if not base_url or not model:
        raise SystemExit("Thiếu LMSTUDIO_URL hoặc LMSTUDIO_MODEL trong provider.env")
    api_key = os.environ.get("LMSTUDIO_API_KEY", "")
    batch_size = args.batch_size or int(os.environ.get("LMSTUDIO_BATCH_SIZE", "8"))
    concurrency = max(1, args.concurrency or int(os.environ.get("LMSTUDIO_CONCURRENCY", "2")))

    import threading

    client = httpx.Client(headers=build_headers(api_key))
    searx_client = httpx.Client()
    active = ensure_model_loaded(
        client, base_url, model,
        int(os.environ.get("LMSTUDIO_CONTEXT_LENGTH", "8192")),
        os.environ.get("LMSTUDIO_AUTOLOAD", "0") == "1",
    )
    ctx = {
        "cfg": cfg,
        "pool": fewshot.build_shot_pool(override, src_by_name, cfg),
        "shot_limit": args.shots,
        "client": client,
        "base_url": base_url,
        "model": active,
        "timeout": float(os.environ.get("LMSTUDIO_TIMEOUT", "180")),
        "reasoning": os.environ.get("LMSTUDIO_REASONING_EFFORT", "").strip(),
        "search": not args.no_search,
        "searx_client": searx_client,
        "searx_url": os.environ.get("SEARX_URL", "http://localhost:8888").rstrip("/"),
        "searx_limit": int(os.environ.get("SEARX_LIMIT", "3")),
        "searx_lang": os.environ.get("SEARX_LANGUAGE", "en"),
        "searx_delay": float(os.environ.get("SEARX_DELAY", "0.8")),
        "searx_engines": os.environ.get("SEARX_ENGINES", "").strip(),
        "searx_cache": searx.SearxCache(paths.searx_cache_file),
        "searx_down": threading.Event(),
    }

    pending = conn.execute(
        "SELECT * FROM items WHERE status='pending' ORDER BY repo_id, name"
    ).fetchall()
    if args.limit:
        pending = pending[: args.limit]
    print(f"Cần dịch {len(pending)} gói (model={active}, batch={batch_size}, song song={concurrency})")

    for round_no in range(1, MAX_ATTEMPTS + 1):
        keys = {(r["repo_id"], r["name"]) for r in pending}
        todo = [
            dict(r)
            for r in conn.execute("SELECT * FROM items WHERE status='pending' ORDER BY repo_id, name")
            if (r["repo_id"], r["name"]) in keys
        ]
        if not todo:
            break
        batches: list[tuple[str, list[dict]]] = []
        for scope in sorted({t["repo_id"] for t in todo}):
            rows = [t for t in todo if t["repo_id"] == scope]
            batches += [(scope, rows[i:i + batch_size]) for i in range(0, len(rows), batch_size)]
        print(f"Lượt {round_no}: {len(todo)} gói, {len(batches)} batch")
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [(s, b, pool.submit(process_batch, ctx, s, b)) for s, b in batches]
            for scope, batch, fut in futures:
                res = fut.result()
                with conn:
                    for r in batch:
                        v = res[r["name"]]
                        if isinstance(v, tuple):
                            conn.execute(
                                "UPDATE items SET status='done', desc=?, note=?, model=? WHERE repo_id=? AND name=?",
                                (v[0], v[1], active, scope, r["name"]),
                            )
                        else:
                            final = round_no >= MAX_ATTEMPTS
                            conn.execute(
                                "UPDATE items SET attempts=attempts+1, status=? WHERE repo_id=? AND name=?",
                                ("failed" if final else "pending", scope, r["name"]),
                            )
                            print(f"  [{scope}/{r['name']}] {v}")
                store.dump_jsonl(conn, paths.cache_file)


if __name__ == "__main__":
    main()
