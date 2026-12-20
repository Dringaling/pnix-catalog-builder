"""Đọc override hiện có và chọn mẫu few-shot theo tag."""

from __future__ import annotations

import csv
from pathlib import Path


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
            if len(r) < 3 or not r[0] or not r[1]:
                continue
            rows.append(
                {"scope": r[0], "name": r[1], "desc": r[2], "note": r[3] if len(r) > 3 else ""}
            )
    return rows


def build_shot_pool(override: list[dict], src_by_name: dict[str, dict], cfg: dict) -> list[dict]:
    """Gộp mẫu config (có note) và mẫu từ override có nguồn trong catalog."""
    pool: list[dict] = []
    for ex in cfg.get("examples", []):
        pool.append(
            {
                "pkg": ex["pkg"],
                "desc": ex["desc"],
                "tags": ex.get("tags", ""),
                "out_desc": ex["out_desc"],
                "out_note": ex.get("out_note", ""),
                "fixed": True,
            }
        )
    seen = {p["pkg"] for p in pool}
    for row in override:
        src = src_by_name.get(row["name"])
        if src is None or row["name"] in seen:
            continue
        seen.add(row["name"])
        pool.append(
            {
                "pkg": row["name"],
                "desc": src["src_desc"],
                "tags": src["tags"],
                "out_desc": row["desc"],
                "out_note": row["note"],
                "fixed": False,
            }
        )
    return pool


def select_shots(pool: list[dict], batch_tags: set[str], limit: int = 30) -> list[dict]:
    """Mẫu cố định trước, sau đó theo số tag trùng giảm dần (ổn định)."""
    fixed = [p for p in pool if p["fixed"]]
    rest = [p for p in pool if not p["fixed"]]

    def score(p: dict) -> int:
        return len(batch_tags & {t for t in p["tags"].split(",") if t})

    ranked = sorted(enumerate(rest), key=lambda ip: (-score(ip[1]), ip[0]))
    chosen = fixed + [p for _, p in ranked]
    return chosen[:limit]
