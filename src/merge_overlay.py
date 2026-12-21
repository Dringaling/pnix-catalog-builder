#!/usr/bin/env python3
"""Merge M199 6-column overlay output into pnix-profiles in one command (2 targets).

Target 1: pnix-profiles/catalog/<distro>/lang/<lang>/<distro>-overlay.tsv
  Columns: scope, repo_id, name, desc_overlay, note_overlay
  Duplicate key (scope, repo_id, name):
    - --overwrite-overlay: always overwrite
    - default: keep existing, fill empty fields; if both desc_overlay differ, ask local LM Studio
      with full context + tags (M197 pattern) to choose the clearer description.

Target 2: pnix-profiles/catalog/<distro>/{<distro>-official,<distro>-community}.tsv
  Non-empty `note` column updates package `note` matched by (name, repo_id).
  Default: fill only empty notes; --overwrite-note: overwrite existing notes.
"""

from __future__ import annotations

import argparse
import csv
import os
from pathlib import Path
import sys
from typing import Callable

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    DEFAULT_DISTRO,
    DEFAULT_LANG,
    PROFILES_CATALOG_DIR,
    ROOT_DIR,
    resolve_overlay_paths,
)
from llm_client import build_headers, chat_json, ensure_model_loaded, load_env_file  # noqa: E402

OVERLAY_HEADER = ("scope", "repo_id", "name", "desc_overlay", "note_overlay")
PKG_HEADER = ("name", "repo_id", "desc", "note", "tags", "repo_url", "long_desc")


def read_tsv_dicts(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    if not path.exists():
        return [], []
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        fields = list(reader.fieldnames or [])
        rows = [dict(r) for r in reader if any(v.strip() for v in r.values())]
    return fields, rows


def write_tsv_dicts(path: Path, header: tuple[str, ...], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tsv.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\t".join(header) + "\n")
        for r in rows:
            vals = [str(r.get(col, "")).replace("\t", " ").replace("\n", " ").strip() for col in header]
            f.write("\t".join(vals) + "\n")
    tmp.replace(path)


def choose_desc_with_llm(
    client: httpx.Client,
    base_url: str,
    model: str,
    timeout: float,
    ctx: dict[str, str],
    existing_desc: str,
    incoming_desc: str,
) -> str:
    schema = {
        "name": "pick_better_desc",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "choice": {"type": "string", "enum": ["existing", "incoming"]},
            },
            "required": ["choice"],
            "additionalProperties": False,
        },
    }
    sys_prompt = (
        "You compare two localized software descriptions for the same Linux package "
        "and choose the clearer, more accurate one. Return strict JSON."
    )
    user_text = (
        f"Package: {ctx.get('name')} (repo: {ctx.get('repo_id')})\n"
        f"English desc: {ctx.get('desc', '')}\n"
        f"Tags: {ctx.get('tags', '')}\n"
        f"Existing description: {existing_desc}\n"
        f"Incoming description: {incoming_desc}\n"
        "Pick 'existing' or 'incoming'."
    )
    data = chat_json(client, base_url, model, sys_prompt, user_text, schema, timeout)
    return incoming_desc if data.get("choice") == "incoming" else existing_desc


def merge_overlay_and_notes(
    src_rows: list[dict[str, str]],
    overlay_rows: list[dict[str, str]],
    official_rows: list[dict[str, str]],
    community_rows: list[dict[str, str]],
    overwrite_overlay: bool = False,
    overwrite_note: bool = False,
    resolver: Callable[[dict[str, str], str, str], str] | None = None,
) -> dict[str, int]:
    """Merge M199 6-column rows into overlay + package note tables (in-place on copies)."""
    stats = {
        "overlay_added": 0,
        "overlay_filled": 0,
        "overlay_overwritten": 0,
        "overlay_conflict_ai": 0,
        "overlay_kept": 0,
        "note_filled": 0,
        "note_overwritten": 0,
        "note_kept": 0,
    }

    pkg_by_key: dict[tuple[str, str], dict[str, str]] = {}
    for row in official_rows:
        pkg_by_key[(row["name"], row["repo_id"])] = row
    for row in community_rows:
        pkg_by_key[(row["name"], row["repo_id"])] = row

    ov_idx: dict[tuple[str, str, str], dict[str, str]] = {
        (r.get("scope", ""), r.get("repo_id", ""), r.get("name", "")): r
        for r in overlay_rows
    }

    for src in src_rows:
        scope = (src.get("scope") or "").strip()
        repo_id = (src.get("repo_id") or "").strip()
        name = (src.get("name") or "").strip()
        desc_ov = (src.get("desc_overlay") or "").strip()
        note_ov = (src.get("note_overlay") or "").strip()
        en_note = (src.get("note") or "").strip()
        if not scope or not name:
            continue

        # Target 1: overlay localization (5 cols)
        if desc_ov or note_ov:
            key = (scope, repo_id, name)
            existing = ov_idx.get(key)
            if existing is None:
                rec = {
                    "scope": scope,
                    "repo_id": repo_id,
                    "name": name,
                    "desc_overlay": desc_ov,
                    "note_overlay": note_ov,
                }
                overlay_rows.append(rec)
                ov_idx[key] = rec
                stats["overlay_added"] += 1
            elif overwrite_overlay:
                existing["desc_overlay"] = desc_ov
                existing["note_overlay"] = note_ov
                stats["overlay_overwritten"] += 1
            else:
                changed = False
                if not existing.get("note_overlay") and note_ov:
                    existing["note_overlay"] = note_ov
                    changed = True
                if not existing.get("desc_overlay") and desc_ov:
                    existing["desc_overlay"] = desc_ov
                    changed = True
                elif (
                    desc_ov
                    and existing.get("desc_overlay")
                    and existing["desc_overlay"] != desc_ov
                    and resolver is not None
                ):
                    ctx = pkg_by_key.get((name, repo_id), {"name": name, "repo_id": repo_id})
                    picked = resolver(ctx, existing["desc_overlay"], desc_ov)
                    if picked != existing["desc_overlay"]:
                        existing["desc_overlay"] = picked
                        changed = True
                    stats["overlay_conflict_ai"] += 1
                if changed:
                    stats["overlay_filled"] += 1
                else:
                    stats["overlay_kept"] += 1

        # Target 2: English note back into official/community TSV
        if en_note:
            pkg_row = pkg_by_key.get((name, repo_id))
            if pkg_row is not None:
                cur_note = (pkg_row.get("note") or "").strip()
                if not cur_note:
                    pkg_row["note"] = en_note
                    stats["note_filled"] += 1
                elif overwrite_note and cur_note != en_note:
                    pkg_row["note"] = en_note
                    stats["note_overwritten"] += 1
                else:
                    stats["note_kept"] += 1

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge M199 6-column overlay TSV into pnix-profiles (2 targets).")
    parser.add_argument("--distro", default=DEFAULT_DISTRO)
    parser.add_argument("--lang", default=DEFAULT_LANG)
    parser.add_argument("--input", type=Path, default=None, help="M199 output TSV (6 cols)")
    parser.add_argument("--overwrite-overlay", action="store_true", help="Always overwrite existing overlay entries")
    parser.add_argument("--overwrite-note", action="store_true", help="Overwrite existing English notes in catalog TSVs")
    parser.add_argument("--no-ai", action="store_true", help="Disable LM Studio conflict resolution for differing desc_overlay")
    parser.add_argument("--dry-run", action="store_true", help="Compute stats without writing files")
    parser.add_argument("--env", default=str(ROOT_DIR / "provider.env"))
    args = parser.parse_args()

    paths = resolve_overlay_paths(args.distro, args.lang)
    src_path = args.input or paths.dist_file
    if not src_path.exists():
        print(f"Error: missing input file {src_path}", file=sys.stderr)
        return 1

    _, src_rows = read_tsv_dicts(src_path)
    _, overlay_rows = read_tsv_dicts(paths.override_file)
    off_path = PROFILES_CATALOG_DIR / args.distro / f"{args.distro}-official.tsv"
    com_path = PROFILES_CATALOG_DIR / args.distro / f"{args.distro}-community.tsv"
    _, official_rows = read_tsv_dicts(off_path)
    _, community_rows = read_tsv_dicts(com_path)

    resolver = None
    client = None
    if not args.no_ai and not args.overwrite_overlay:
        load_env_file(Path(args.env))
        base_url = os.environ.get("LMSTUDIO_URL", "").rstrip("/")
        model = os.environ.get("LMSTUDIO_MODEL", "")
        api_key = os.environ.get("LMSTUDIO_API_KEY", "")
        timeout = float(os.environ.get("LMSTUDIO_TIMEOUT", "120"))
        if base_url and model:
            client = httpx.Client(headers=build_headers(api_key))
            active_model = ensure_model_loaded(
                client,
                base_url,
                model,
                int(os.environ.get("LMSTUDIO_CONTEXT_LENGTH", "8192")),
                os.environ.get("LMSTUDIO_AUTOLOAD", "0") == "1",
            )
            resolver = lambda ctx, cur, inc: choose_desc_with_llm(
                client, base_url, active_model, timeout, ctx, cur, inc
            )

    try:
        stats = merge_overlay_and_notes(
            src_rows=src_rows,
            overlay_rows=overlay_rows,
            official_rows=official_rows,
            community_rows=community_rows,
            overwrite_overlay=args.overwrite_overlay,
            overwrite_note=args.overwrite_note,
            resolver=resolver,
        )
    finally:
        if client is not None:
            client.close()

    print(f"Merge stats ({src_path.name}): {stats}")
    if not args.dry_run:
        write_tsv_dicts(paths.override_file, OVERLAY_HEADER, overlay_rows)
        if stats["note_filled"] or stats["note_overwritten"]:
            write_tsv_dicts(off_path, PKG_HEADER, official_rows)
            write_tsv_dicts(com_path, PKG_HEADER, community_rows)
        print(f"Updated {paths.override_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
