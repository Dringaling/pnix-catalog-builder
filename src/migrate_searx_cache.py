#!/usr/bin/env python3
"""One-time migration: convert clean overlay_desc_searx.jsonl into unified searx_cache.jsonl.

Key rule: composite key (name, query), keeping entries whose first query token matches a
known package name in pnix-profiles/catalog/<distro>/{official,community}.tsv.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import json
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from common import CACHE_DIR, PROFILES_CATALOG_DIR  # noqa: E402
from llm_pipeline.searx_prefetch import SearxCache  # noqa: E402


def load_known_names(catalog_root: Path) -> set[str]:
    names: set[str] = set()
    for tsv in list(catalog_root.glob("*/*-official.tsv")) + list(catalog_root.glob("*/*-community.tsv")):
        with tsv.open("r", encoding="utf-8") as f:
            header = f.readline().rstrip("\r\n").split("\t")
            try:
                name_idx = header.index("name")
            except ValueError:
                name_idx = 0
            for raw in f:
                line = raw.rstrip("\r\n")
                if not line:
                    continue
                cols = line.split("\t")
                if name_idx < len(cols) and cols[name_idx]:
                    names.add(cols[name_idx])
    return names


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate overlay_desc_searx.jsonl -> unified searx_cache.jsonl")
    parser.add_argument("--src", type=Path, default=CACHE_DIR / "overlay_desc_searx.jsonl")
    parser.add_argument("--dst", type=Path, default=CACHE_DIR / "searx_cache.jsonl")
    parser.add_argument("--catalog-root", type=Path, default=PROFILES_CATALOG_DIR)
    parser.add_argument("--drop-old", action="store_true", help="Remove old src after successful migration")
    args = parser.parse_args()

    known = load_known_names(args.catalog_root)
    if not args.src.exists():
        print(f"Source not found: {args.src} (nothing to migrate)")
        return 0

    kept = 0
    dropped = 0
    cache = SearxCache(Path("/nonexistent-empty-cache"))
    cache.path = args.dst

    with args.src.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                dropped += 1
                continue
            query = str(item.get("query") or "").strip()
            snippets = str(item.get("snippets") or "")
            fetched_at = str(item.get("fetched_at") or "")
            if not query or not snippets.strip():
                dropped += 1
                continue
            first_tok = query.split()[0]
            if first_tok not in known:
                dropped += 1
                continue
            cache.put(first_tok, query, snippets, fetched_at=fetched_at)
            kept += 1

    cache.flush()
    print(f"Migrated {kept} entries (dropped {dropped}) -> {args.dst}")
    if args.drop_old and args.src.exists():
        args.src.unlink()
        print(f"Removed old file: {args.src}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
