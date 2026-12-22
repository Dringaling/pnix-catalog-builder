#!/usr/bin/env python3
"""Reset cached AI decisions or generated overlay fields without deleting DB files or searx cache."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import sqlite3
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from common import DEFAULT_CATALOG, DEFAULT_DISTRO, DEFAULT_LANG, resolve_catalog_paths, resolve_overlay_paths  # noqa: E402


def reset_desc_decision(distro: str, catalog: str) -> int:
    paths = resolve_catalog_paths(distro, catalog)
    p = paths.ai_cache_file
    if not p.exists():
        print(f"Missing {p} (nothing to reset)")
        return 0
    rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    count = 0
    for r in rows:
        if r.get("decision") or r.get("targets"):
            r["decision"] = ""
            r["targets"] = []
            count += 1
    tmp = p.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(p)
    print(f"Reset {count} desc decision(s) in {p}")
    return 0


def reset_overlay_decision(distro: str, lang: str) -> int:
    paths = resolve_overlay_paths(distro, lang)
    nj = 0
    if paths.cache_file.exists():
        rows = [json.loads(ln) for ln in paths.cache_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        for r in rows:
            if r.get("decision") or r.get("targets"):
                r["decision"] = ""
                r["targets"] = []
                nj += 1
        tmp = paths.cache_file.with_suffix(".jsonl.tmp")
        tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8", newline="\n")
        tmp.replace(paths.cache_file)

    nt = 0
    if paths.dist_file.exists():
        with paths.dist_file.open("r", encoding="utf-8", newline="") as f:
            rd = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
            fields = list(rd.fieldnames or [])
            trows = list(rd)
        if "decision" in fields:
            for r in trows:
                if r.get("decision"):
                    r["decision"] = ""
                    nt += 1
            tmp = paths.dist_file.with_suffix(".tsv.tmp")
            with tmp.open("w", encoding="utf-8", newline="\n") as f:
                w = csv.DictWriter(f, fieldnames=fields, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_NONE)
                w.writeheader()
                w.writerows(trows)
            tmp.replace(paths.dist_file)

    nd = 0
    if paths.db_file.exists():
        conn = sqlite3.connect(paths.db_file)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
        if "decision" in cols:
            nd = conn.execute("UPDATE items SET decision = '' WHERE decision != ''").rowcount
            conn.commit()
        conn.close()

    print(f"Reset overlay decisions: jsonl={nj}, tsv={nt}, db={nd}")
    return 0


def reset_overlay(distro: str, lang: str) -> int:
    paths = resolve_overlay_paths(distro, lang)
    nj = 0
    if paths.cache_file.exists():
        rows = [json.loads(ln) for ln in paths.cache_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        for r in rows:
            r["desc_overlay"] = ""
            r["note_overlay"] = ""
            r["note"] = ""
            r["decision"] = ""
            r["targets"] = []
            nj += 1
        tmp = paths.cache_file.with_suffix(".jsonl.tmp")
        tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8", newline="\n")
        tmp.replace(paths.cache_file)

    nd = 0
    if paths.db_file.exists():
        conn = sqlite3.connect(paths.db_file)
        nd = conn.execute(
            "UPDATE items SET status = 'pending', desc = '', note = '', "
            "desc_overlay = '', note_overlay = '', out_note = '', decision = '', "
            "attempts = 0, last_error = '' WHERE status != 'skipped_existing'"
        ).rowcount
        conn.commit()
        conn.close()

    print(f"Reset AI overlay fields: jsonl={nj}, db={nd}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Reset cached AI decisions or overlay fields.")
    parser.add_argument("action", choices=("desc-decision", "overlay-decision", "overlay"))
    parser.add_argument("--distro", default=DEFAULT_DISTRO)
    parser.add_argument("--catalog", default=DEFAULT_CATALOG)
    parser.add_argument("--lang", default=DEFAULT_LANG)
    args = parser.parse_args()

    if args.action == "desc-decision":
        return reset_desc_decision(args.distro, args.catalog)
    if args.action == "overlay-decision":
        return reset_overlay_decision(args.distro, args.lang)
    return reset_overlay(args.distro, args.lang)


if __name__ == "__main__":
    raise SystemExit(main())
