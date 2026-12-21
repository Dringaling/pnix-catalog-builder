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


def build_schema(allow_search: bool = True) -> dict:
    props: dict[str, dict] = {
        "pkg": {"type": "string"},
        "desc": {"type": "string"},
        "note": {"type": "string"},
    }
    required = ["pkg", "desc", "note"]
    if allow_search:
        props["search_query"] = {"type": "string"}
        required.append("search_query")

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
                        "properties": props,
                        "required": required,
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
    desc_max = int(cfg["desc_max"])
    note_max = int(cfg["note_max"])
    lines = [
        f"You write short software package descriptions in {lang_name} for a Linux package catalog.",
        f"Target language for desc and note: {lang_name} (code: {cfg['lang_code']}). Keep package/command names and well-known technical terms unchanged.",
        "Return every input package exactly once with pkg copied verbatim (do not drop or rename any package).",
        f"desc: 1-2 short plain sentences, up to about {desc_max} characters (aim for 80-160).",
        f"note: optional practical hint, up to about {note_max} characters; empty string \"\" if none.",
        "Never use tab or newline characters. Do not invent features you cannot infer.",
    ]
    lines += [f"- {g}" for g in cfg.get("guidelines", [])]
    if allow_search:
        lines += [
            "search_query: leave empty string \"\" if you already know what the software does from pkg + desc (including most -devel, -dbg, docs, fonts, and well-known apps).",
            "Only return a short ENGLISH web search query (3-8 words, include 'linux' or software role to avoid word ambiguity) when desc is cryptic, a playful tagline, or too vague to tell what the software does.",
            "When search_query is non-empty, still write a safe minimal desc based strictly on input (fallback if search returns nothing).",
        ]
    else:
        lines += [
            "Use search_context (if present) as reference facts about what the package does; ignore unrelated SEO/noise and do not copy URLs.",
        ]
    return "\n".join(lines)


def _format_shot(shot: dict, include_search_field: bool, include_context: bool = False) -> str:
    inp = {"pkg": shot["pkg"], "desc": shot["desc"], "tags": shot["tags"]}
    if include_context and shot.get("search_context"):
        inp["search_context"] = shot["search_context"]
    out = {"pkg": shot["pkg"], "desc": shot["out_desc"], "note": shot["out_note"]}
    if include_search_field:
        out["search_query"] = shot.get("out_search_query", "")
    return json.dumps({"input": inp, "output": out}, ensure_ascii=False)


def build_user_text(
    cfg: dict,
    shots: list[dict],
    batch: list[dict],
    allow_search: bool = True,
) -> str:
    has_ctx = any(item.get("search_context") for item in batch)
    effective_search = allow_search and not has_ctx

    parts = [f"Examples (input -> {cfg['lang_name']} output object inside results):"]
    for s in shots:
        parts.append(_format_shot(s, include_search_field=effective_search))

    if effective_search:
        for s in cfg.get("search_examples", []):
            parts.append(_format_shot(s, include_search_field=True))
    elif has_ctx:
        for s in cfg.get("search_context_examples", []):
            parts.append(_format_shot(s, include_search_field=False, include_context=True))

    parts.append(
        f"\nNow return {{\"results\": [...]}} with EXACTLY {len(batch)} items in the same order for:"
    )
    parts.append("[")
    parts.append(",\n".join(json.dumps(item, ensure_ascii=False) for item in batch))
    parts.append("]")
    return "\n".join(parts)
