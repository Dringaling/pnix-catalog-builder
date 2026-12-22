#!/usr/bin/env python3
"""Merge M199 7-column overlay output into pnix-profiles (2 phases, batched + resumable).

Source TSV header: scope, repo_id, name, desc_overlay, note_overlay, note, decision
  - decision: "" (pending AI), "existing", or "candidate" (persisted to both TSV & overlay_desc.jsonl)

Phase 1 (immediate, no LLM):
  - Target 1: add new rows to <distro>-overlay.tsv; fill empty columns.
  - Target 2: fill empty `note` columns in <distro>-{official,community}.tsv
    (overwrites when --overwrite-note is set).
  - Flag --excluded-existed: skip every column that already has data (only fill empty cells).
  - Reuse cached decision != "" for deterministic resume.
  - Collect remaining desc_overlay conflicts and report exact count.

Phase 2 (batched & concurrent via llm_pipeline.phase_runner):
  - Loads prompt & few-shot examples from config/merge_overlay/default.toml
    with fail-fast taxonomy validation.
  - Runs batches in parallel (--batch-size, --concurrency).
  - Writes decision ("existing"/"candidate") to BOTH TSV & overlay_desc.jsonl immediately
    after every completed batch so Ctrl+C resumes cleanly without re-asking decided pairs.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import sys

import httpx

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
from llm_client import build_headers, chat_json, ensure_model_loaded, load_env_file  # noqa: E402
from llm_pipeline.phase_runner import run_batches_parallel  # noqa: E402
from llm_pipeline.prompt_cfg import load_prompt_config  # noqa: E402

SRC_HEADER = ("scope", "repo_id", "name", "desc_overlay", "note_overlay", "note", "decision")
OVERLAY_HEADER = ("scope", "repo_id", "name", "desc_overlay", "note_overlay")
PKG_HEADER = ("name", "repo_id", "desc", "note", "tags", "repo_url", "long_desc")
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


def sync_decisions_to_jsonl(jsonl_path: Path, decisions: dict[tuple[str, str, str], str]) -> int:
    """Update `decision` field inside overlay_desc.jsonl in-place (atomic)."""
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
            scope = str(item.get("scope") or "").strip()
            repo_id = str(item.get("repo_id") or "").strip()
            name = str(item.get("name") or "").strip()
            dec = decisions.get((scope, repo_id, name))
            if dec is not None and item.get("decision") != dec:
                item["decision"] = dec
                updated += 1
            fout.write(json.dumps(item, ensure_ascii=False) + "\n")
    tmp.replace(jsonl_path)
    return updated


def build_decision_schema() -> dict:
    return {
        "name": "merge_overlay_decisions",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "scope": {"type": "string"},
                            "repo_id": {"type": "string"},
                            "name": {"type": "string"},
                            "decision": {"type": "string", "enum": ["existing", "candidate"]},
                        },
                        "required": ["scope", "repo_id", "name", "decision"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["results"],
            "additionalProperties": False,
        },
    }


def build_decision_prompts(cfg: dict, batch: list[dict]) -> tuple[str, str]:
    sys_lines = [cfg.get("system_role", "")]
    sys_lines += [f"- {g}" for g in cfg.get("guidelines", [])]
    sys_prompt = "\n".join(ln for ln in sys_lines if ln)

    parts = ["Examples:"]
    for ex in cfg.get("examples", []):
        inp = {
            "scope": ex.get("scope", "void"),
            "repo_id": ex.get("repo_id", "void"),
            "name": ex["name"],
            "tags": ex.get("tags", ""),
            "en_desc": ex.get("en_desc", ""),
            "existing": ex["existing"],
            "candidate": ex["candidate"],
        }
        out = {
            "scope": inp["scope"],
            "repo_id": inp["repo_id"],
            "name": inp["name"],
            "decision": ex["out_decision"],
        }
        parts.append(json.dumps({"input": inp, "output": out}, ensure_ascii=False))
    parts.append(f"\nNow return {{\"results\": [...]}} with EXACTLY {len(batch)} items for:")
    parts.append(json.dumps(batch, ensure_ascii=False))
    return sys_prompt, "\n".join(parts)


def phase1_merge(
    src_rows: list[dict[str, str]],
    overlay_rows: list[dict[str, str]],
    official_rows: list[dict[str, str]],
    community_rows: list[dict[str, str]],
    overwrite_overlay: bool = False,
    overwrite_note: bool = False,
    excluded_existed: bool = False,
) -> tuple[dict[str, int], list[dict]]:
    """Apply all non-conflict merges and return (stats, pending_conflicts)."""
    stats = {
        "overlay_added": 0,
        "overlay_filled": 0,
        "overlay_overwritten": 0,
        "overlay_reused_decision": 0,
        "overlay_conflicts": 0,
        "overlay_kept": 0,
        "note_filled": 0,
        "note_overwritten": 0,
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
                if not (existing.get("note_overlay") or "").strip() and note_ov:
                    existing["note_overlay"] = note_ov
                    changed = True
                cur_desc = (existing.get("desc_overlay") or "").strip()
                if not cur_desc and desc_ov:
                    existing["desc_overlay"] = desc_ov
                    changed = True
                elif desc_ov and cur_desc and cur_desc != desc_ov and not excluded_existed:
                    if prev_dec in ("existing", "candidate"):
                        if prev_dec == "candidate":
                            existing["desc_overlay"] = desc_ov
                            changed = True
                        stats["overlay_reused_decision"] += 1
                    else:
                        ctx = pkg_by_key.get((name, repo_id), {})
                        conflicts.append(
                            {
                                "scope": scope,
                                "repo_id": repo_id,
                                "name": name,
                                "tags": ctx.get("tags", ""),
                                "en_desc": ctx.get("desc", ""),
                                "existing": cur_desc,
                                "candidate": desc_ov,
                                "_src": src,
                                "_ov": existing,
                            }
                        )
                        stats["overlay_conflicts"] += 1
                elif changed:
                    stats["overlay_filled"] += 1
                else:
                    stats["overlay_kept"] += 1
                # Fall through to Target 2 (English note).

        # Target 2: English note -> official/community TSV
        if en_note:
            pkg_row = pkg_by_key.get((name, repo_id))
            if pkg_row is not None:
                cur_note = (pkg_row.get("note") or "").strip()
                if not cur_note:
                    pkg_row["note"] = en_note
                    stats["note_filled"] += 1
                elif overwrite_note and not excluded_existed and cur_note != en_note:
                    pkg_row["note"] = en_note
                    stats["note_overwritten"] += 1
                else:
                    stats["note_kept"] += 1

    return stats, conflicts


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge M199 7-column overlay TSV into pnix-profiles (2 phases).")
    parser.add_argument("--distro", default=DEFAULT_DISTRO)
    parser.add_argument("--lang", default=DEFAULT_LANG)
    parser.add_argument("--input", type=Path, default=None, help="M199 output TSV (7 cols)")
    parser.add_argument("--prompt-config", type=Path, default=None)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--overwrite-overlay", action="store_true", help="Always overwrite existing overlay entries")
    parser.add_argument("--overwrite-note", action="store_true", help="Overwrite existing English notes")
    parser.add_argument("--excluded-existed", action="store_true", help="Skip every column that already has data")
    parser.add_argument("--no-ai", action="store_true", help="Skip Phase 2 LLM conflict resolution")
    parser.add_argument("--dry-run", action="store_true")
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

    stats, conflicts = phase1_merge(
        src_rows=src_rows,
        overlay_rows=overlay_rows,
        official_rows=official_rows,
        community_rows=community_rows,
        overwrite_overlay=args.overwrite_overlay,
        overwrite_note=args.overwrite_note,
        excluded_existed=args.excluded_existed,
    )
    print(f"[Phase 1] {stats} | pending_ai_conflicts={len(conflicts)}", flush=True)

    if not args.dry_run:
        write_tsv_dicts(paths.override_file, OVERLAY_HEADER, overlay_rows)
        if stats["note_filled"] or stats["note_overwritten"]:
            write_tsv_dicts(off_path, PKG_HEADER, official_rows)
            write_tsv_dicts(com_path, PKG_HEADER, community_rows)

    if not conflicts or args.no_ai or args.dry_run:
        return 0

    prompt_cfg = load_prompt_config(args.prompt_config or DEFAULT_PROMPT_CFG, taxonomy_path=DEFAULT_TAXONOMY)
    load_env_file(Path(args.env))
    base_url = os.environ.get("LMSTUDIO_URL", "").rstrip("/")
    model = os.environ.get("LMSTUDIO_MODEL", "")
    api_key = os.environ.get("LMSTUDIO_API_KEY", "")
    timeout = float(os.environ.get("LMSTUDIO_TIMEOUT", "120"))
    if not base_url or not model:
        print("Warning: LMSTUDIO_URL/MODEL not set; skipping Phase 2.", file=sys.stderr)
        return 0

    batches = [conflicts[i : i + args.batch_size] for i in range(0, len(conflicts), args.batch_size)]
    schema = build_decision_schema()
    limits = httpx.Limits(max_connections=args.concurrency + 2, max_keepalive_connections=args.concurrency + 2)
    print(f"[Phase 2] Resolving {len(conflicts)} conflicts in {len(batches)} batches (batch={args.batch_size}, concurrency={args.concurrency})", flush=True)

    with httpx.Client(headers=build_headers(api_key), limits=limits) as client:
        active_model = ensure_model_loaded(
            client,
            base_url,
            model,
            int(os.environ.get("LMSTUDIO_CONTEXT_LENGTH", "8192")),
            os.environ.get("LMSTUDIO_AUTOLOAD", "0") == "1",
        )

        def call_batch(chunk: list[dict]) -> dict:
            payload = [
                {k: it[k] for k in ("scope", "repo_id", "name", "tags", "en_desc", "existing", "candidate")}
                for it in chunk
            ]
            sp, up = build_decision_prompts(prompt_cfg, payload)
            return chat_json(client, base_url, active_model, sp, up, schema, timeout)

        def on_batch(idx: int, total: int, chunk: list[dict], raw: dict, dt: float) -> None:
            by_key = {
                (r.get("scope", ""), r.get("repo_id", ""), r.get("name", "")): r.get("decision")
                for r in (raw.get("results") or [])
            }
            batch_decs: dict[tuple[str, str, str], str] = {}
            cand_n = 0
            exist_n = 0
            for it in chunk:
                key = (it["scope"], it["repo_id"], it["name"])
                dec = by_key.get(key)
                if dec not in ("existing", "candidate"):
                    continue
                it["_src"]["decision"] = dec
                batch_decs[key] = dec
                if dec == "candidate":
                    it["_ov"]["desc_overlay"] = it["candidate"]
                    cand_n += 1
                else:
                    exist_n += 1
            write_tsv_dicts(paths.override_file, OVERLAY_HEADER, overlay_rows)
            write_tsv_dicts(src_path, SRC_HEADER, src_rows)
            sync_decisions_to_jsonl(paths.cache_file, batch_decs)
            print(f"  [Phase 2 {idx}/{total}] ({len(chunk)} pairs, {dt:.1f}s): candidate={cand_n} existing={exist_n} (saved)", flush=True)

        run_batches_parallel(batches, call_batch, on_batch, concurrency=args.concurrency, label="MergeAI")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
