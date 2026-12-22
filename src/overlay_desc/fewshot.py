"""Read existing 5-column overlay TSV and select few-shot examples by tag coverage."""

from __future__ import annotations

import csv
from pathlib import Path


def _parse_tags(raw: str) -> set[str]:
    return {t.strip() for t in raw.split(",") if t.strip()}


def _order_for_coverage(items: list[dict], initial_tags: set[str] | None = None) -> list[dict]:
    remaining = list(items)
    ordered: list[dict] = []
    covered = set(initial_tags) if initial_tags else set()
    while remaining:
        next_round: list[dict] = []
        picked_any = False
        for p in remaining:
            tags = _parse_tags(p["tags"])
            if tags - covered:
                ordered.append(p)
                covered.update(tags)
                picked_any = True
            else:
                next_round.append(p)
        if not picked_any:
            if covered:
                covered = set()
                continue
            ordered.extend(next_round)
            break
        remaining = next_round
        covered = set()
    return ordered


def read_override(path: Path) -> list[dict]:
    """Read 5-column overlay TSV (scope, repo_id, name, desc_overlay, note_overlay). Missing -> []."""
    if not path.exists():
        return []
    rows: list[dict] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        if not reader.fieldnames:
            return []
        for r in reader:
            scope = (r.get("scope") or "").strip()
            repo_id = (r.get("repo_id") or "").strip()
            name = (r.get("name") or "").strip()
            desc_ov = (r.get("desc_overlay") or "").strip()
            note_ov = (r.get("note_overlay") or "").strip()
            if not scope or not name or (not desc_ov and not note_ov):
                continue
            rows.append(
                {
                    "scope": scope,
                    "repo_id": repo_id,
                    "name": name,
                    "desc_overlay": desc_ov,
                    "note_overlay": note_ov,
                }
            )
    return rows


def build_shot_pool(override: list[dict], src_by_name: dict[str, dict], cfg: dict) -> list[dict]:
    """Combine fixed TOML examples and coverage-ordered overlay TSV rows."""
    fixed: list[dict] = []
    fixed_tags: set[str] = set()
    for ex in cfg.get("examples", []):
        tags_str = ex.get("tags", "")
        fixed.append(
            {
                "name": ex["name"],
                "desc": ex["desc"],
                "note": ex.get("note", ""),
                "tags": tags_str,
                "out_desc_overlay": ex["out_desc_overlay"],
                "out_note_overlay": ex.get("out_note_overlay", ""),
                "out_note": ex.get("out_note", ""),
                "fixed": True,
            }
        )
        fixed_tags.update(_parse_tags(tags_str))

    seen = {p["name"] for p in fixed}
    for key in ("search_examples", "search_context_examples"):
        seen.update(ex["name"] for ex in cfg.get(key, []) if ex.get("name"))

    rest: list[dict] = []
    for row in override:
        src = src_by_name.get(row["name"])
        if src is None or row["name"] in seen:
            continue
        seen.add(row["name"])
        rest.append(
            {
                "name": row["name"],
                "desc": src["src_desc"],
                "note": src.get("src_note", ""),
                "tags": src["tags"],
                "out_desc_overlay": row["desc_overlay"],
                "out_note_overlay": row["note_overlay"],
                "out_note": "",
                "fixed": False,
            }
        )
    return fixed + _order_for_coverage(rest, fixed_tags)


def select_shots(
    pool: list[dict],
    batch_tags: set[str],
    limit: int = 30,
    dynamic: bool = False,
) -> list[dict]:
    if limit <= 0:
        return []
    if not dynamic:
        return pool[:limit]
    fixed = [p for p in pool if p["fixed"]]
    rest = [p for p in pool if not p["fixed"]]

    def score(p: dict) -> int:
        return len(batch_tags & _parse_tags(p["tags"]))

    ranked = sorted(enumerate(rest), key=lambda ip: (-score(ip[1]), ip[0]))
    return (fixed + [p for _, p in ranked])[:limit]
