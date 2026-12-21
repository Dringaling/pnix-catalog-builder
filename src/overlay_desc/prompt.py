"""Prompt and JSON schema builder for M199 overlay_desc (reuses llm_pipeline.prompt_cfg)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from llm_pipeline.prompt_cfg import (  # noqa: E402
    build_user_text as _shared_build_user_text,
    load_prompt_config,
)


def load_lang_config(path: Path, lang: str, taxonomy_path: Path | None = None) -> dict:
    if not path.exists():
        raise SystemExit(
            f"Unsupported language '{lang}': missing {path}. "
            "Add config/overlay_desc/<lang>.toml to enable."
        )
    cfg = load_prompt_config(path, taxonomy_path=taxonomy_path)
    for key in ("lang_code", "lang_name", "desc_max", "note_max"):
        if key not in cfg:
            raise SystemExit(f"{path}: missing required key '{key}'")
    if cfg["lang_code"] != lang:
        print(f"Warning: lang_code={cfg['lang_code']} != --lang={lang}", file=sys.stderr)
    return cfg


def build_schema(allow_search: bool = True) -> dict:
    props: dict[str, dict] = {
        "pkg": {"type": "string"},
        "desc": {"type": "string"},
        "note": {"type": "string"},
        "out_note": {"type": "string"},
    }
    required = ["pkg", "desc", "note", "out_note"]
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
        f"desc: 1-2 short plain sentences in {lang_name}, up to about {desc_max} characters.",
        f"note: optional practical hint in {lang_name}, up to about {note_max} characters; empty string \"\" if none.",
        "out_note: ENGLISH short usage hint ONLY when (a) input note is missing/empty and a hint adds real value, OR (b) input note is ambiguous / does not add value. Otherwise return \"\".",
        "Never use tab or newline characters. Do not invent features you cannot infer.",
    ]
    lines += [f"- {g}" for g in cfg.get("guidelines", [])]
    if allow_search:
        lines += [
            "search_query: leave \"\" if you already know what the software does or cached_search is enough.",
            "Only return a short ENGLISH web search query (3-8 words) when desc is cryptic or cached_search is junk/insufficient.",
            "When search_query is non-empty, still write a safe minimal desc based strictly on input.",
        ]
    else:
        lines += [
            "Use search_context (if present) as reference facts; ignore unrelated noise and do not copy URLs.",
        ]
    return "\n".join(lines)


def _format_shot(shot: dict, include_search_field: bool, include_context: bool = False) -> str:
    inp: dict = {"pkg": shot["pkg"], "desc": shot["desc"], "tags": shot["tags"]}
    if shot.get("note"):
        inp["note"] = shot["note"]
    if include_context and shot.get("search_context"):
        inp["search_context"] = shot["search_context"]
    out: dict = {
        "pkg": shot["pkg"],
        "desc": shot["out_desc"],
        "note": shot["out_note"],
        "out_note": shot.get("out_en_note", ""),
    }
    if include_search_field:
        out["search_query"] = shot.get("out_search_query", "")
    return json.dumps({"input": inp, "output": out}, ensure_ascii=False)


def build_user_text(
    cfg: dict,
    shots: list[dict],
    batch: list[dict],
    allow_search: bool = True,
) -> str:
    return _shared_build_user_text(
        cfg=cfg,
        shots=shots,
        batch=batch,
        format_shot=_format_shot,
        allow_search=allow_search,
    )
