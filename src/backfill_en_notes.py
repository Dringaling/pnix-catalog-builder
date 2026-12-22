import csv
import json
import os
from pathlib import Path
import sys
import httpx

BUILDER = Path("/home/void/Projects/pnix/pnix-catalog-builder")
sys.path.insert(0, str(BUILDER / "src"))

from llm_client import build_headers, chat_json, ensure_model_loaded, load_env_file
from llm_pipeline.phase_runner import run_batches_parallel
from llm_pipeline.searx_prefetch import SearxCache, clean_snippets

load_env_file(BUILDER / "provider.env")
base_url = os.environ["LMSTUDIO_URL"].rstrip("/")
model = os.environ["LMSTUDIO_MODEL"]
api_key = os.environ.get("LMSTUDIO_API_KEY", "")

dist_tsv = BUILDER / "dist" / "void" / "vi" / "void-overlay.tsv"
cache_jsonl = BUILDER / "cache" / "void" / "vi" / "overlay_desc.jsonl"
searx_cache = SearxCache(BUILDER / "cache" / "searx_cache.jsonl")

with dist_tsv.open("r", encoding="utf-8", newline="") as f:
    rows = [dict(r) for r in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)]

header = ("scope", "repo_id", "name", "desc_overlay", "note_overlay", "note", "decision")
for r in rows:
    r.setdefault("decision", "")

targets = [
    r for r in rows
    if (r.get("note_overlay") or "").strip() and not (r.get("note") or "").strip()
]
print(f"Total rows={len(rows)}, needing EN note={len(targets)}", flush=True)

def save_all() -> None:
    tmp = dist_tsv.with_suffix(".tsv.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\t".join(header) + "\n")
        for r in rows:
            vals = [str(r.get(c, "")).replace("\t", " ").replace("\n", " ").strip() for c in header]
            f.write("\t".join(vals) + "\n")
    tmp.replace(dist_tsv)

if not targets:
    save_all()
    raise SystemExit(0)

schema = {
    "name": "backfill_en_notes",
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
                        "note": {"type": "string"},
                    },
                    "required": ["scope", "repo_id", "name", "note"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["results"],
        "additionalProperties": False,
    },
}
sys_p = (
    "Translate each Vietnamese package usage hint (note_overlay) into one concise, natural ENGLISH usage note (<= 100 chars). "
    "Use cached_search snippets as technical reference if provided. Do NOT repeat the package description; keep package/command names unchanged. "
    "No tabs or newlines. Echo exact scope, repo_id, and name verbatim."
)

batches = [targets[i : i + 16] for i in range(0, len(targets), 16)]
updated_total = 0
note_map: dict[tuple[str, str, str], str] = {}
limits = httpx.Limits(max_connections=4, max_keepalive_connections=4)

with httpx.Client(headers=build_headers(api_key), limits=limits) as client:
    active = ensure_model_loaded(client, base_url, model, int(os.environ.get("LMSTUDIO_CONTEXT_LENGTH", "8192")), False)

    def call_batch(chunk):
        payload = []
        for r in chunk:
            it = {
                "scope": r["scope"],
                "repo_id": r["repo_id"],
                "name": r["name"],
                "note_overlay": r["note_overlay"],
            }
            cached = searx_cache.list_for_name(r["name"])
            if cached:
                it["cached_search"] = clean_snippets(cached[0]["snippets"], r["name"], max_blocks=1, searx_lang="en")[:400]
            payload.append(it)
        return chat_json(
            client, base_url, active, sys_p,
            "Translate note_overlay -> English note for:\n" + json.dumps(payload, ensure_ascii=False),
            schema, timeout=120.0,
        )

    def on_batch(idx, total, chunk, raw, dt):
        global updated_total
        by_key = {(x["scope"], x["repo_id"], x["name"]): x["note"] for x in (raw.get("results") or [])}
        n_ok = 0
        for r in chunk:
            key = (r["scope"], r["repo_id"], r["name"])
            en = " ".join(str(by_key.get(key) or "").replace("\t", " ").replace("\n", " ").split())
            if en and not (r.get("note") or "").strip():
                r["note"] = en
                note_map[key] = en
                n_ok += 1
                updated_total += 1
        save_all()
        if idx % 10 == 0 or idx == total or idx == 1:
            print(f"  [{idx}/{total}] +{n_ok} EN notes ({dt:.1f}s), total={updated_total}", flush=True)

    run_batches_parallel(batches, call_batch, on_batch, concurrency=2, label="BackfillNote")

# Sync newly generated EN notes into overlay_desc.jsonl
if cache_jsonl.exists() and note_map:
    tmp = cache_jsonl.with_suffix(".jsonl.tmp")
    with cache_jsonl.open("r", encoding="utf-8") as fin, tmp.open("w", encoding="utf-8", newline="\n") as fout:
        for line in fin:
            raw = line.strip()
            if not raw:
                continue
            item = json.loads(raw)
            key = (str(item.get("scope") or ""), str(item.get("repo_id") or ""), str(item.get("name") or ""))
            if key in note_map and not item.get("note"):
                item["note"] = note_map[key]
            item.setdefault("decision", "")
            fout.write(json.dumps(item, ensure_ascii=False) + "\n")
    tmp.replace(cache_jsonl)

print(f"DONE! Backfilled {updated_total} EN notes into {dist_tsv.name} (and synced to overlay_desc.jsonl).", flush=True)
