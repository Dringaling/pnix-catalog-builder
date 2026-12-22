#!/usr/bin/env python3
"""Merge M199 7-column overlay output into pnix-profiles (2 phases, batched + resumable).

Source TSV header: scope, repo_id, name, desc_overlay, note_overlay, note, decision
  - decision: "" (pending AI), "existing", or "candidate" (persisted to both TSV & overlay.jsonl)

Phase 1 (immediate, no LLM):
  - Target 1: add new rows to <distro>-overlay.tsv; fill empty columns.
  - Target 2: fill empty `note` columns in <distro>-{official,community}.tsv
    (overwrites when --overwrite-note is set).
  - Flag --excluded-existed: skip every column that already has data (only fill empty cells).
  - Identical values (after strip) are always skipped (never sent to LLM).
  - Only fields listed in --targets (default: desc_overlay) trigger LLM conflict resolution.
  - Reuse cached decision != "" for deterministic resume.

Phase 2 (batched & concurrent via llm_pipeline.merge_resolver):
  - Uses load_lmstudio_config (CLI > provider.env > default).
  - Loads prompt & few-shot examples from config/merge_overlay/default.toml (taxonomy-checked).
  - Writes decision ("existing"/"candidate") + targets to TSV & overlay.jsonl after every batch.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    CONFIG_DIR,
    DEFAULT_DISTRO,
    DEFAULT_LANG,
    PROFILES_CATALOG_DIR,
    ROOT_DIR,
    resolve_overlay_paths,
)
from llm_client import load_lmstudio_config  # noqa: E402
from llm_pipeline.merge_resolver import parse_targets, resolve_conflicts_batched  # noqa: E402

SRC_HEADER = ("scope", "repo_id", "name", "desc_overlay", "note_overlay", "note", "decision")
OVERLAY_HEADER = ("scope", "repo_id", "name", "desc_overlay", "note_overlay")
PKG_HEADER = ("name", "repo_id", "desc", "note", "tags", "repo_url", "long_desc")
ALLOWED_TARGETS = ("desc_overlay", "note_overlay", "note")
DEFAULT_TARGETS = ("desc_overlay",)
DEFAULT_PROMPT_CFG = CONFIG_DIR / "merge_overlay" / "default.toml"
DEFAULT_TAXONOMY = CONFIG_DIR / "taxonomy.toml"


def read_tsv_dicts(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    if not path.exists():
        return [], []
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        fields = list(reader.fieldnames or [])
        rows = [dict(r) for r in reader if any((v or "").strip() for v in r.values())]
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


def sync_decisions_to_jsonl(
    jsonl_path: Path,
    decisions: dict[tuple[str, str, str], str],
    targets: list[str],
) -> int:
    """Update `decision` and `targets` inside overlay.jsonl in-place (atomic)."""
    if not jsonl_path.exists() or not decisions:
        return 0
    updated = 0
    tmp = jsonl_path.with_suffix(".jsonl.tmp")
    with jsonl_path.open("r", encoding="utf-8") as fin, tmp.open("w", encoding="utf-8", newline="\n") as fout:
        for line in fin:
            raw = line.strip()
            if not raw:
                continue
            item = json.loads(raw)
            key = (
                str(item.get("scope") or "").strip(),
                str(item.get("repo_id") or "").strip(),
                str(item.get("name") or "").strip(),
            )
            dec = decisions.get(key)
            if dec is not None:
                item["decision"] = dec
                item["targets"] = targets
                updated += 1
            fout.write(json.dumps(item, ensure_ascii=False) + "\n")
    tmp.replace(jsonl_path)
    return updated


def phase1_merge(
    src_rows: list[dict[str, str]],
    overlay_rows: list[dict[str, str]],
    official_rows: list[dict[str, str]],
    community_rows: list[dict[str, str]],
    overwrite_overlay: bool = False,
    overwrite_note: bool = False,
    excluded_existed: bool = False,
    targets: list[str] | None = None,
) -> tuple[dict[str, int], list[dict]]:
    """Apply non-conflict merges and return (stats, pending_conflicts)."""
    active_targets = set(targets if targets is not None else DEFAULT_TARGETS)
    stats = {
        "overlay_added": 0,
        "overlay_filled": 0,
        "overlay_overwritten": 0,
        "overlay_reused_decision": 0,
        "overlay_conflicts": 0,
        "overlay_kept": 0,
        "note_filled": 0,
        "note_overwritten": 0,
        "note_conflicts": 0,
        "note_kept": 0,
    }
    pkg_by_key = {(r["name"], r["repo_id"]): r for r in official_rows}
    for r in community_rows:
        pkg_by_key[(r["name"], r["repo_id"])] = r
    ov_idx = {(r.get("scope", ""), r.get("repo_id", ""), r.get("name", "")): r for r in overlay_rows}
    conflicts: list[dict] = []

    for src in src_rows:
        scope = (src.get("scope") or "").strip()
        repo_id = (src.get("repo_id") or "").strip()
        name = (src.get("name") or "").strip()
        desc_ov = (src.get("desc_overlay") or "").strip()
        note_ov = (src.get("note_overlay") or "").strip()
        en_note = (src.get("note") or "").strip()
        prev_dec = (src.get("decision") or "").strip()
        if not scope or not name:
            continue

        ctx = pkg_by_key.get((name, repo_id), {})

        # Target 1: overlay localization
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
            elif overwrite_overlay and not excluded_existed:
                existing["desc_overlay"] = desc_ov
                existing["note_overlay"] = note_ov
                src["decision"] = "candidate"
                stats["overlay_overwritten"] += 1
            else:
                changed = False
                for field, cand in (("desc_overlay", desc_ov), ("note_overlay", note_ov)):
                    if not cand:
                        continue
                    cur = (existing.get(field) or "").strip()
                    if not cur:
                        existing[field] = cand
                        changed = True
                    elif cur != cand and not excluded_existed and field in active_targets:
                        if prev_dec in ("existing", "candidate"):
                            if prev_dec == "candidate":
                                existing[field] = cand
                                changed = True
                            stats["overlay_reused_decision"] += 1
                        else:
                            conflicts.append(
                                {
                                    "scope": scope,
                                    "repo_id": repo_id,
                                    "name": name,
                                    "field": field,
                                    "tags": ctx.get("tags", ""),
                                    "en_desc": ctx.get("desc", ""),
                                    "existing": cur,
                                    "candidate": cand,
                                    "_src": src,
                                    "_dst": existing,
                                }
                            )
                            stats["overlay_conflicts"] += 1
                if changed:
                    stats["overlay_filled"] += 1
                else:
                    stats["overlay_kept"] += 1

        # Target 2: English note -> official/community TSV
        if en_note:
            pkg_row = pkg_by_key.get((name, repo_id))
            if pkg_row is not None:
                cur_note = (pkg_row.get("note") or "").strip()
                if not cur_note:
                    pkg_row["note"] = en_note
                    stats["note_filled"] += 1
                elif cur_note != en_note and not excluded_existed:
                    if overwrite_note:
                        pkg_row["note"] = en_note
                        stats["note_overwritten"] += 1
                    elif "note" in active_targets:
                        if prev_dec in ("existing", "candidate"):
                            if prev_dec == "candidate":
                                pkg_row["note"] = en_note
                            stats["overlay_reused_decision"] += 1
                        else:
                            conflicts.append(
                                {
                                    "scope": scope,
                                    "repo_id": repo_id,
                                    "name": name,
                                    "field": "note",
                                    "tags": ctx.get("tags", ""),
                                    "en_desc": ctx.get("desc", ""),
                                    "existing": cur_note,
                                    "candidate": en_note,
                                    "_src": src,
                                    "_dst": pkg_row,
                                }
                            )
                            stats["note_conflicts"] += 1
                    else:
                        stats["note_kept"] += 1
                else:
                    stats["note_kept"] += 1

    return stats, conflicts


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge M199 7-column overlay TSV into pnix-profiles (2 phases).")
    parser.add_argument("--distro", default=DEFAULT_DISTRO)
    parser.add_argument("--lang", default=DEFAULT_LANG)
    parser.add_argument("--input", type=Path, default=None, help="M199 output TSV (7 cols)")
    parser.add_argument("--prompt-config", type=Path, default=None)
    parser.add_argument("--targets", default="desc_overlay", help="Comma-separated fields to LLM-resolve (desc_overlay,note_overlay,note|all)")
    parser.add_argument("--batch-size", type=int, default=0, help="Override LMSTUDIO_BATCH_SIZE from provider.env")
    parser.add_argument("--concurrency", type=int, default=0, help="Override LMSTUDIO_CONCURRENCY from provider.env")
    parser.add_argument("--overwrite-overlay", action="store_true", help="Always overwrite existing overlay entries")
    parser.add_argument("--overwrite-note", action="store_true", help="Overwrite existing English notes")
    parser.add_argument("--excluded-existed", action="store_true", help="Skip every column that already has data")
    parser.add_argument("--no-ai", action="store_true", help="Skip Phase 2 LLM conflict resolution")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--env", default=str(ROOT_DIR / "provider.env"))
    args = parser.parse_args()

    targets = parse_targets(args.targets, ALLOWED_TARGETS, DEFAULT_TARGETS)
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

    stats, conflicts = phase1_merge(
        src_rows=src_rows,
        overlay_rows=overlay_rows,
        official_rows=official_rows,
        community_rows=community_rows,
        overwrite_overlay=args.overwrite_overlay,
        overwrite_note=args.overwrite_note,
        excluded_existed=args.excluded_existed,
        targets=targets,
    )
    print(f"[Phase 1] targets={targets} {stats} | pending_ai_conflicts={len(conflicts)}", flush=True)

    if not args.dry_run:
        write_tsv_dicts(paths.override_file, OVERLAY_HEADER, overlay_rows)
        if stats["note_filled"] or stats["note_overwritten"]:
            write_tsv_dicts(off_path, PKG_HEADER, official_rows)
            write_tsv_dicts(com_path, PKG_HEADER, community_rows)

    if not conflicts or args.no_ai or args.dry_run:
        return 0

    lm_cfg = load_lmstudio_config(
        Path(args.env),
        batch_size=args.batch_size,
        concurrency=args.concurrency,
    )

    def on_batch_done(resolved: list[tuple[dict, str]]) -> None:
        batch_decs: dict[tuple[str, str, str], str] = {}
        touched_pkg = False
        for it, dec in resolved:
            it["_src"]["decision"] = dec
            batch_decs[(it["scope"], it["repo_id"], it["name"])] = dec
            if dec == "candidate":
                it["_dst"][it["field"]] = it["candidate"]
                if it["field"] == "note":
                    touched_pkg = True
        write_tsv_dicts(paths.override_file, OVERLAY_HEADER, overlay_rows)
        if touched_pkg:
            write_tsv_dicts(off_path, PKG_HEADER, official_rows)
            write_tsv_dicts(com_path, PKG_HEADER, community_rows)
        write_tsv_dicts(src_path, SRC_HEADER, src_rows)
        sync_decisions_to_jsonl(paths.cache_file, batch_decs, targets)

    resolve_conflicts_batched(
        conflicts=conflicts,
        lm_cfg=lm_cfg,
        prompt_cfg_path=args.prompt_config or DEFAULT_PROMPT_CFG,
        taxonomy_path=DEFAULT_TAXONOMY,
        on_batch_done=on_batch_done,
        label="MergeOverlay",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
