#store.py
"""SQLite + JSONL cache + export TSV cho overlay desc."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import sqlite3

HEADER = ("scope", "name", "desc", "note")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    repo_id      TEXT NOT NULL,
    name         TEXT NOT NULL,
    catalog      TEXT NOT NULL DEFAULT '',
    src_desc     TEXT NOT NULL DEFAULT '',
    tags         TEXT NOT NULL DEFAULT '',
    desc_hash    TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'pending',
    desc         TEXT NOT NULL DEFAULT '',
    note         TEXT NOT NULL DEFAULT '',
    model        TEXT NOT NULL DEFAULT '',
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo_id, name)
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);

CREATE TABLE IF NOT EXISTS search_queue (
    repo_id       TEXT NOT NULL,
    name          TEXT NOT NULL,
    desc_hash     TEXT NOT NULL,
    search_query  TEXT NOT NULL DEFAULT '',
    snippets_json TEXT NOT NULL DEFAULT '',
    fetched       INTEGER NOT NULL DEFAULT 0,
    fetch_error   TEXT NOT NULL DEFAULT '',
    fallback_ok   INTEGER NOT NULL DEFAULT 0,
    fallback_desc TEXT NOT NULL DEFAULT '',
    fallback_note TEXT NOT NULL DEFAULT '',
    attempts      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo_id, name)
);
"""


def src_hash(name: str, desc: str, tags: str) -> str:
    return hashlib.sha256(f"{name}|{desc}|{tags}".encode("utf-8")).hexdigest()[:12]


def is_overridden(distro: str, repo_id: str, name: str, keys: set[tuple[str, str]]) -> bool:
    """Override tay khớp theo (repo_id, name); scope cũ 'community' khớp mọi repo ngoài official."""
    if (repo_id, name) in keys:
        return True
    return repo_id != distro and ("community", name) in keys


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(items)").fetchall()}
    if "last_error" not in cols:
        with conn:
            conn.execute("ALTER TABLE items ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
    return conn


def read_catalog_tsv(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        for r in reader:
            if r.get("pkg"):
                rows.append(
                    {
                        "pkg": r["pkg"],
                        "desc": r.get("desc", ""),
                        "tags": r.get("tags", ""),
                        "repo_id": r.get("repo_id") or "",
                    }
                )
    return rows


def sync_items(
    conn: sqlite3.Connection,
    distro: str,
    catalog: str,
    rows: list[dict],
    override_keys: set[tuple[str, str]],
) -> None:
    """Đồng bộ nguồn vào DB; khoá (repo_id, name). Đổi hash thì dịch lại; có override tay thì bỏ qua."""
    existing = {
        (r["repo_id"], r["name"]): r
        for r in conn.execute("SELECT * FROM items WHERE catalog = ?", (catalog,)).fetchall()
    }
    seen: set[tuple[str, str]] = set()
    with conn:
        for r in rows:
            name = r["pkg"]
            repo_id = r.get("repo_id") or distro
            key = (repo_id, name)
            seen.add(key)
            h = src_hash(name, r["desc"], r["tags"])
            skipped = is_overridden(distro, repo_id, name, override_keys)
            old = existing.get(key)
            if old is None or old["desc_hash"] != h:
                conn.execute(
                    "INSERT OR REPLACE INTO items (repo_id, name, catalog, src_desc, tags, desc_hash, status)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (repo_id, name, catalog, r["desc"], r["tags"], h,
                     "skipped_existing" if skipped else "pending"),
                )
            elif skipped and old["status"] != "skipped_existing":
                conn.execute(
                    "UPDATE items SET status='skipped_existing', last_error='' WHERE repo_id=? AND name=?",
                    key,
                )
        for key in set(existing) - seen:
            conn.execute("DELETE FROM items WHERE repo_id=? AND name=?", key)


def hydrate_from_jsonl(conn: sqlite3.Connection, path: Path) -> int:
    if not path.exists():
        return 0
    restored = 0
    with conn:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            it = json.loads(line)
            cur = conn.execute(
                "UPDATE items SET status='done', desc=?, note=?, model=?, last_error='' "
                "WHERE repo_id=? AND name=? AND desc_hash=? AND status='pending'",
                (it["desc"], it.get("note", ""), it.get("model", ""),
                 it["repo_id"], it["name"], it["desc_hash"]),
            )
            restored += cur.rowcount
    return restored

def cleanup_search_queue(conn: sqlite3.Connection) -> int:
    """Dọn dòng search_queue mồ côi, đổi desc_hash hoặc đã done/pending/skipped_existing."""
    with conn:
        cur = conn.execute(
            """
            DELETE FROM search_queue
            WHERE NOT EXISTS (
                SELECT 1 FROM items
                WHERE items.repo_id = search_queue.repo_id
                  AND items.name = search_queue.name
                  AND items.desc_hash = search_queue.desc_hash
                  AND items.status IN ('need_search', 'failed')
            )
            """
        )
    return cur.rowcount

def dump_jsonl(conn: sqlite3.Connection, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = conn.execute(
        "SELECT repo_id, name, desc_hash, desc, note, model FROM items "
        "WHERE status='done' ORDER BY repo_id, name"
    ).fetchall()
    tmp = path.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(dict(r), ensure_ascii=False) + "\n")
    tmp.replace(path)
    return len(rows)


def export_tsv(conn: sqlite3.Connection, override: list[dict], out: Path, distro: str = "void") -> int:
    """Override tay trước (giữ thứ tự), sau đó dòng sinh tự động theo (scope, name)."""
    manual = {(r["scope"], r["name"]) for r in override}
    generated = [
        r
        for r in conn.execute(
            "SELECT repo_id AS scope, name, desc, note FROM items WHERE status='done' ORDER BY repo_id, name"
        ).fetchall()
        if not is_overridden(distro, r["scope"], r["name"], manual)
    ]
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tsv.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        f.write("\t".join(HEADER) + "\n")
        for r in override:
            f.write(f"{r['scope']}\t{r['name']}\t{r['desc']}\t{r['note']}\n")
        for r in generated:
            f.write(f"{r['scope']}\t{r['name']}\t{r['desc']}\t{r['note']}\n")
    tmp.replace(out)
    return len(override) + len(generated)
