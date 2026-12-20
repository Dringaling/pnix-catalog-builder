"""Dựng prompt và JSON schema theo cấu hình ngôn ngữ."""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path


def load_lang_config(path: Path, lang: str) -> dict:
    if not path.exists():
        raise SystemExit(
            f"Chưa hỗ trợ ngôn ngữ '{lang}': thiếu {path}. "
            "Thêm config/overlay_desc/<lang>.toml để bật."
        )
    with path.open("rb") as f:
        cfg = tomllib.load(f)
    for key in ("lang_code", "lang_name", "desc_max", "note_max"):
        if key not in cfg:
            raise SystemExit(f"{path}: thiếu khoá '{key}'")
    if cfg["lang_code"] != lang:
        print(f"Cảnh báo: lang_code={cfg['lang_code']} khác --lang={lang}", file=sys.stderr)
    return cfg


def build_schema() -> dict:
    return {
        "name": "overlay_desc",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "pkg": {"type": "string"},
                            "desc": {"type": "string"},
                            "note": {"type": "string"},
                            "search_query": {"type": "string"},
                        },
                        "required": ["pkg", "desc", "note", "search_query"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["results"],
            "additionalProperties": False,
        },
    }


def build_system_prompt(cfg: dict, allow_search: bool) -> str:
    lang_name = cfg["lang_name"]
    lines = [
        f"You write short software package descriptions in {lang_name} for a Linux package catalog.",
        f"Target language: {lang_name} (code: {cfg['lang_code']}). Output ONLY {lang_name} text.",
        "For every input package return: pkg (unchanged), desc, note, search_query.",
        f"desc: 1-2 sentences, up to about {cfg['desc_max']} characters, plain and easy to understand.",
        f"note: optional advice, up to about {cfg['note_max']} characters; empty string if none.",
        "Never use tab or newline characters. Do not invent features you cannot infer.",
    ]
    lines += [f"- {g}" for g in cfg.get("guidelines", [])]
    if allow_search:
        lines.append(
            "search_query: leave empty if you understand the package. If the description is "
            "ambiguous, return an ENGLISH web search query of 3-8 words to clarify it."
        )
    else:
        lines.append(
            "search_query: always return an empty string. Use the provided search_context if present."
        )
    return "\n".join(lines)


def build_user_text(cfg: dict, shots: list[dict], batch: list[dict]) -> str:
    parts = [f"Examples (source -> {cfg['lang_name']} output):"]
    for s in shots:
        parts.append(
            json.dumps(
                {
                    "input": {"pkg": s["pkg"], "desc": s["desc"], "tags": s["tags"]},
                    "output": {"desc": s["out_desc"], "note": s["out_note"]},
                },
                ensure_ascii=False,
            )
        )
    parts.append(f"\nNow write {cfg['lang_name']} output for these packages:")
    parts.append(json.dumps(batch, ensure_ascii=False, indent=1))
    return "\n".join(parts)
