"""Shared batched, resumable LLM conflict resolver for merge_overlay and merge_to_profiles."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

import httpx

from llm_client import LMStudioConfig, chat_json, ensure_model_loaded
from llm_pipeline.phase_runner import run_batches_parallel
from llm_pipeline.prompt_cfg import load_prompt_config


def parse_targets(raw: str, allowed: tuple[str, ...], default: tuple[str, ...]) -> list[str]:
    """Parse comma-separated merge resolve targets and validate against allowed set."""
    val = (raw or "").strip()
    if not val:
        return list(default)
    items = [t.strip() for t in val.split(",") if t.strip()]
    if "all" in items:
        return list(allowed)
    invalid = [t for t in items if t not in allowed]
    if invalid:
        raise ValueError(f"Invalid resolve target(s): {', '.join(invalid)} (allowed: {', '.join(allowed)}, all)")
    out: list[str] = []
    for t in items:
        if t not in out:
            out.append(t)
    return out


def build_decision_schema() -> dict:
    return {
        "name": "merge_field_decisions",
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
                            "field": {"type": "string"},
                            "decision": {"type": "string", "enum": ["existing", "candidate"]},
                        },
                        "required": ["scope", "repo_id", "name", "field", "decision"],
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
            "field": ex.get("field", "desc_overlay"),
            "tags": ex.get("tags", ""),
            "en_desc": ex.get("en_desc", ""),
            "existing": ex["existing"],
            "candidate": ex["candidate"],
        }
        out = {
            "scope": inp["scope"],
            "repo_id": inp["repo_id"],
            "name": inp["name"],
            "field": inp["field"],
            "decision": ex["out_decision"],
        }
        parts.append(json.dumps({"input": inp, "output": out}, ensure_ascii=False))
    parts.append(f"\nNow return {{\"results\": [...]}} with EXACTLY {len(batch)} items for:")
    parts.append(json.dumps(batch, ensure_ascii=False))
    return sys_prompt, "\n".join(parts)


def resolve_conflicts_batched(
    conflicts: list[dict],
    lm_cfg: LMStudioConfig,
    prompt_cfg_path: Path,
    taxonomy_path: Path,
    on_batch_done: Callable[[list[tuple[dict, str]]], None],
    label: str = "MergeAI",
) -> None:
    """Resolve field conflicts in parallel batches using LMStudioConfig from provider.env."""
    if not conflicts:
        return
    if not lm_cfg.base_url or not lm_cfg.model:
        print(f"Warning: LMSTUDIO_URL/MODEL not set; skipping {label}.", flush=True)
        return

    prompt_cfg = load_prompt_config(prompt_cfg_path, taxonomy_path=taxonomy_path)
    schema = build_decision_schema()
    batches = [
        conflicts[i : i + lm_cfg.batch_size]
        for i in range(0, len(conflicts), lm_cfg.batch_size)
    ]
    limits = httpx.Limits(
        max_connections=lm_cfg.concurrency + 2,
        max_keepalive_connections=lm_cfg.concurrency + 2,
    )
    print(
        f"[{label}] Resolving {len(conflicts)} conflicts in {len(batches)} batches "
        f"(batch={lm_cfg.batch_size}, concurrency={lm_cfg.concurrency}, model={lm_cfg.model})",
        flush=True,
    )

    headers = {"Content-Type": "application/json"}
    if lm_cfg.api_key:
        headers["Authorization"] = f"Bearer {lm_cfg.api_key}"

    with httpx.Client(headers=headers, limits=limits) as client:
        active_model = ensure_model_loaded(
            client, lm_cfg.base_url, lm_cfg.model, lm_cfg.context_length, lm_cfg.autoload
        )

        def call_batch(chunk: list[dict]) -> dict:
            payload = [
                {
                    "scope": it.get("scope", ""),
                    "repo_id": it.get("repo_id", ""),
                    "name": it["name"],
                    "field": it["field"],
                    "tags": it.get("tags", ""),
                    "en_desc": it.get("en_desc", ""),
                    "existing": it["existing"],
                    "candidate": it["candidate"],
                }
                for it in chunk
            ]
            sp, up = build_decision_prompts(prompt_cfg, payload)
            return chat_json(
                client, lm_cfg.base_url, active_model, sp, up, schema, lm_cfg.timeout,
                reasoning_effort=lm_cfg.resolve_reasoning_effort,
            )

        def on_batch(idx: int, total: int, chunk: list[dict], raw: dict, dt: float) -> None:
            by_key = {
                (r.get("scope", ""), r.get("repo_id", ""), r.get("name", ""), r.get("field", "")): r.get("decision")
                for r in (raw.get("results") or [])
            }
            resolved: list[tuple[dict, str]] = []
            cand_n = 0
            exist_n = 0
            for it in chunk:
                key = (it.get("scope", ""), it.get("repo_id", ""), it["name"], it["field"])
                dec = by_key.get(key)
                if dec not in ("existing", "candidate"):
                    continue
                resolved.append((it, dec))
                if dec == "candidate":
                    cand_n += 1
                else:
                    exist_n += 1
            if resolved:
                on_batch_done(resolved)
            print(
                f"  [{label} {idx}/{total}] ({len(chunk)} pairs, {dt:.1f}s): "
                f"candidate={cand_n} existing={exist_n} (saved)",
                flush=True,
            )

        run_batches_parallel(batches, call_batch, on_batch, concurrency=lm_cfg.concurrency, label=label)
