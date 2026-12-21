"""Unified TOML prompt/few-shot loader with fail-fast taxonomy validation."""

from __future__ import annotations

import json
from pathlib import Path
import tomllib
from typing import Callable

DEFAULT_LANG_CODE = "en"
DEFAULT_LANG_NAME = "English"
DEFAULT_FORBIDDEN_CHARS_REGEX = r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{2,}"

EXAMPLE_SECTIONS = (
    "examples",
    "search_examples",
    "search_context_examples",
    "cached_search_examples",
)


def load_taxonomy_keys(path: Path) -> set[str]:
    """Load valid tag keys from config/taxonomy.toml."""
    if not path.exists():
        raise FileNotFoundError(f"Missing taxonomy file: {path}")
    with path.open("rb") as f:
        data = tomllib.load(f)
    root = data.get("tags", data)
    keys: set[str] = set()

    def walk(node: dict) -> None:
        for k, v in node.items():
            if isinstance(v, str):
                keys.add(k.strip())
            elif isinstance(v, dict):
                walk(v)

    if isinstance(root, dict):
        walk(root)
    if not keys:
        raise ValueError(f"No tags found in {path}")
    return keys


def _split_tags(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(t).strip() for t in value if str(t).strip()]
    if isinstance(value, str):
        return [t.strip() for t in value.split(",") if t.strip()]
    return []


def validate_prompt_taxonomy(cfg: dict, valid_tags: set[str], source: str = "<prompt>") -> None:
    """Fail fast if any tag in prompt examples is missing from taxonomy.toml."""
    errors: list[str] = []
    for section in EXAMPLE_SECTIONS:
        for idx, shot in enumerate(cfg.get(section, ()), start=1):
            label = shot.get("name") or shot.get("pkg") or f"#{idx}"
            for field in ("tags", "seed_tags", "out_tags"):
                if field not in shot:
                    continue
                for tg in _split_tags(shot[field]):
                    if tg not in valid_tags:
                        errors.append(f"{source} [{section}] ({label}).{field}: unknown tag {tg!r}")
    if errors:
        raise ValueError("Prompt taxonomy validation failed:\n  - " + "\n  - ".join(errors))


def load_prompt_config(path: Path, taxonomy_path: Path | None = None) -> dict:
    """Load a prompt TOML config with shared defaults and optional taxonomy check."""
    if not path.exists():
        raise FileNotFoundError(f"Missing prompt config: {path}")
    with path.open("rb") as f:
        cfg = tomllib.load(f)

    cfg.setdefault("lang_code", DEFAULT_LANG_CODE)
    cfg.setdefault("lang_name", DEFAULT_LANG_NAME)
    cfg.setdefault("forbidden_chars_regex", DEFAULT_FORBIDDEN_CHARS_REGEX)
    cfg.setdefault("system_role", "")
    cfg.setdefault("guidelines", [])

    if taxonomy_path is not None:
        valid_tags = load_taxonomy_keys(taxonomy_path)
        validate_prompt_taxonomy(cfg, valid_tags, source=str(path))

    return cfg


def build_user_text(
    cfg: dict,
    shots: list[dict],
    batch: list[dict],
    format_shot: Callable[[dict, bool, bool], str],
    allow_search: bool = True,
    header: str = "",
) -> str:
    """Build user prompt text combining few-shot examples and the target batch."""
    has_ctx = any(item.get("search_context") for item in batch)
    has_cached = any(item.get("cached_search") for item in batch)
    effective_search = allow_search and not has_ctx

    parts: list[str] = []
    if header:
        parts.append(header)
    else:
        parts.append(f"Examples (input -> {cfg['lang_name']} output object inside results):")

    for s in shots:
        parts.append(format_shot(s, effective_search, False))

    if effective_search:
        for s in cfg.get("search_examples", ()):
            parts.append(format_shot(s, True, False))
        if has_cached:
            for s in cfg.get("cached_search_examples", ()):
                parts.append(format_shot(s, True, False))
    elif has_ctx:
        for s in cfg.get("search_context_examples", ()):
            parts.append(format_shot(s, False, True))

    parts.append(
        f"\nNow return {{\"results\": [...]}} with EXACTLY {len(batch)} items in the same order for:"
    )
    parts.append("[")
    parts.append(",\n".join(json.dumps(item, ensure_ascii=False) for item in batch))
    parts.append("]")
    return "\n".join(parts)
