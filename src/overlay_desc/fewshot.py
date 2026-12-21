"""Đọc override hiện có và chọn mẫu few-shot theo tag."""

from __future__ import annotations

import csv
from pathlib import Path


def _parse_tags(raw: str) -> set[str]:
    return {t.strip() for t in raw.split(",") if t.strip()}


def _order_for_coverage(items: list[dict], initial_tags: set[str] | None = None) -> list[dict]:
    """Sắp xếp ổn định một lần: ưu tiên các mẫu giúp phủ tối đa tag khác nhau (chưa có trong fixed)."""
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
    """Đọc override TSV (3 hoặc 4 cột). Thiếu file -> []."""
    if not path.exists():
        return []
    rows: list[dict] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        header = next(reader, None)
        if header is None:
            return []
        for r in reader:
            if len(r) < 3:
                continue
            scope = r[0].strip()
            name = r[1].strip()
            desc = r[2].strip()
            note = r[3].strip() if len(r) > 3 else ""
            if not scope or not name or not desc:
                continue
            rows.append({"scope": scope, "name": name, "desc": desc, "note": note})
    return rows


def build_shot_pool(override: list[dict], src_by_name: dict[str, dict], cfg: dict) -> list[dict]:
    """Gộp mẫu config (cố định) và mẫu từ override có nguồn trong catalog, đã sắp xếp ổn định."""
    fixed: list[dict] = []
    fixed_tags: set[str] = set()
    for ex in cfg.get("examples", []):
        tags_str = ex.get("tags", "")
        fixed.append(
            {
                "pkg": ex["pkg"],
                "desc": ex["desc"],
                "tags": tags_str,
                "out_desc": ex["out_desc"],
                "out_note": ex.get("out_note", ""),
                "fixed": True,
            }
        )
        fixed_tags.update(_parse_tags(tags_str))

    seen = {p["pkg"] for p in fixed}
    # Tránh trùng với các mẫu search ở prompt.py (ví dụ bat, mtr).
    for key in ("search_examples", "search_context_examples"):
        seen.update(ex["pkg"] for ex in cfg.get(key, []) if ex.get("pkg"))

    rest: list[dict] = []
    for row in override:
        src = src_by_name.get(row["name"])
        if src is None or row["name"] in seen:
            continue
        seen.add(row["name"])
        rest.append(
            {
                "pkg": row["name"],
                "desc": src["src_desc"],
                "tags": src["tags"],
                "out_desc": row["desc"],
                "out_note": row["note"],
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
    """Mặc định giữ thứ tự cố định của pool để tận dụng prefix cache.

    Đặt dynamic=True nếu batch đã được gom theo tag và muốn chấm điểm lại theo batch_tags.
    """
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
