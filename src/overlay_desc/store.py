"""SQLite + JSONL cache + 6-column TSV export for M199 overlay_desc."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import sqlite3

HEADER = ("scope", "repo_id", "name", "desc_overlay", "note_overlay", "note", "decision")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    name         TEXT NOT NULL,
    repo_id      TEXT NOT NULL,
    scope        TEXT NOT NULL DEFAULT '',
    catalog      TEXT NOT NULL DEFAULT '',
    src_desc     TEXT NOT NULL DEFAULT '',
    src_note     TEXT NOT NULL DEFAULT '',
    tags         TEXT NOT NULL DEFAULT '',
    desc_hash    TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'pending',
    desc         TEXT NOT NULL DEFAULT '',
    note         TEXT NOT NULL DEFAULT '',
    desc_overlay TEXT NOT NULL DEFAULT '',
    note_overlay TEXT NOT NULL DEFAULT '',
    out_note     TEXT NOT NULL DEFAULT '',
    decision     TEXT NOT NULL DEFAULT '',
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


def src_hash(name: str, desc: str, tags: str, note: str = "") -> str:
    payload = f"{name}|{desc}|{tags}" if not note else f"{name}|{desc}|{tags}|{note}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _scope_for_repo(distro: str, repo_id: str) -> str:
    if not repo_id or repo_id == distro:
        return distro
    return "community"


def is_overridden(
    distro: str,
    repo_id: str,
    name: str,
    keys: set[tuple[str, str, str]],
) -> bool:
    """Match overlay key by (scope, repo_id, name) or generic (scope, '', name)."""
    scope = _scope_for_repo(distro, repo_id)
    if (scope, repo_id, name) in keys:
        return True
    if (scope, "", name) in keys:
        return True
    if scope == "community" and (distro, "", name) in keys:
        return False
    return False


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    with conn:
        _ensure_column(conn, "items", "scope", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "items", "src_note", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "items", "desc_overlay", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "items", "note_overlay", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "items", "out_note", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "items", "decision", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "items", "last_error", "TEXT NOT NULL DEFAULT ''")
        # Backfill new overlay columns from legacy desc/note columns if empty.
        conn.execute(
            "UPDATE items SET desc_overlay = desc WHERE desc_overlay = '' AND desc != ''"
        )
        conn.execute(
            "UPDATE items SET note_overlay = note WHERE note_overlay = '' AND note != ''"
        )
    return conn


def read_catalog_tsv(path: Path) -> list[dict]:
    """Read a 7-column package catalog TSV (name, repo_id, desc, note, tags, repo_url, long_desc)."""
    rows: list[dict] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        for r in reader:
            name = (r.get("name") or "").strip()
            if not name:
                continue
            rows.append(
                {
                    "pkg": name,
                    "name": name,
                    "repo_id": (r.get("repo_id") or "").strip(),
                    "desc": r.get("desc", ""),
                    "note": r.get("note", ""),
                    "tags": r.get("tags", ""),
                }
            )
    return rows


def sync_items(
    conn: sqlite3.Connection,
    distro: str,
    catalog: str,
    rows: list[dict],
    override_keys: set[tuple[str, str, str]],
) -> None:
    """Sync source catalog rows into DB; preserve cached items when desc_hash matches."""
    existing = {
        (r["repo_id"], r["name"]): r
        for r in conn.execute("SELECT * FROM items WHERE catalog = ?", (catalog,)).fetchall()
    }
    seen: set[tuple[str, str]] = set()
    with conn:
        for r in rows:
            name = r.get("name") or r["pkg"]
            repo_id = r.get("repo_id") or distro
            scope = _scope_for_repo(distro, repo_id)
            key = (repo_id, name)
            seen.add(key)
            note = r.get("note", "")
            h = src_hash(name, r["desc"], r["tags"], note=note)
            skipped = is_overridden(distro, repo_id, name, override_keys)
            old = existing.get(key)
            if old is None or old["desc_hash"] != h:
                conn.execute(
                    "INSERT OR REPLACE INTO items "
                    "(name, repo_id, scope, catalog, src_desc, src_note, tags, desc_hash, status)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        name,
                        repo_id,
                        scope,
                        catalog,
                        r["desc"],
                        note,
                        r["tags"],
                        h,
                        "skipped_existing" if skipped else "pending",
                    ),
                )
            else:
                if old["scope"] != scope:
                    conn.execute(
                        "UPDATE items SET scope=? WHERE repo_id=? AND name=?",
                        (scope, repo_id, name),
                    )
                if skipped and old["status"] != "skipped_existing":
                    conn.execute(
                        "UPDATE items SET status='skipped_existing', last_error='' WHERE repo_id=? AND name=?",
                        key,
                    )
        for key in set(existing) - seen:
            conn.execute("DELETE FROM items WHERE repo_id=? AND name=?", key)


def hydrate_from_jsonl(conn: sqlite3.Connection, path: Path) -> int:
    """Restore cached results from legacy or new JSONL format."""
    if not path.exists():
        return 0
    restored = 0
    with conn:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            it = json.loads(line)
            desc_ov = it.get("desc_overlay") or it.get("desc", "")
            note_ov = it.get("note_overlay") or it.get("note", "")
            out_note = it.get("out_note", "") if "out_note" in it else it.get("note", "") if "desc_overlay" in it else ""
            decision = it.get("decision", "")
            cur = conn.execute(
                "UPDATE items SET status='done', desc=?, note=?, desc_overlay=?, note_overlay=?, "
                "out_note=?, decision=?, model=?, last_error='' "
                "WHERE repo_id=? AND name=? AND desc_hash=? AND status='pending'",
                (
                    desc_ov,
                    note_ov,
                    desc_ov,
                    note_ov,
                    out_note,
                    decision,
                    it.get("model", ""),
                    it["repo_id"],
                    it["name"],
                    it["desc_hash"],
                ),
            )
            restored += cur.rowcount
    return restored


def cleanup_search_queue(conn: sqlite3.Connection) -> int:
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
        "SELECT scope, repo_id, name, desc_hash, desc_overlay, note_overlay, out_note, decision, model "
        "FROM items WHERE status='done' ORDER BY name, repo_id"
    ).fetchall()
    tmp = path.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            rec = {
                "scope": r["scope"],
                "repo_id": r["repo_id"],
                "name": r["name"],
                "desc_hash": r["desc_hash"],
                "desc_overlay": r["desc_overlay"],
                "note_overlay": r["note_overlay"],
                "note": r["out_note"],
                "decision": r["decision"],
                "targets": [],
                "model": r["model"],
            }
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    tmp.replace(path)
    return len(rows)


def export_tsv(
    conn: sqlite3.Connection,
    override: list[dict],
    out: Path,
    distro: str = "void",
) -> int:
    """Export 6-column TSV: scope, repo_id, name, desc_overlay, note_overlay, note."""
    manual = {
        (r.get("scope", ""), r.get("repo_id", ""), r["name"])
        for r in override
    }
    generated = [
        r
        for r in conn.execute(
            "SELECT scope, repo_id, name, desc_overlay, note_overlay, out_note, decision "
            "FROM items WHERE status='done' ORDER BY scope, repo_id, name"
        ).fetchall()
        if not is_overridden(distro, r["repo_id"], r["name"], manual)
    ]
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tsv.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\t".join(HEADER) + "\n")
        for r in override:
            scope = r.get("scope") or distro
            repo_id = r.get("repo_id", "")
            desc_ov = r.get("desc_overlay") or r.get("desc", "")
            note_ov = r.get("note_overlay") or r.get("note", "")
            f.write(f"{scope}\t{repo_id}\t{r['name']}\t{desc_ov}\t{note_ov}\t\t\n")
        for r in generated:
            scope = r["scope"] or _scope_for_repo(distro, r["repo_id"])
            f.write(
                f"{scope}\t{r['repo_id']}\t{r['name']}\t{r['desc_overlay']}\t{r['note_overlay']}\t{r['out_note']}\t{r['decision']}\n"
            )
    tmp.replace(out)
    return len(override) + len(generated)
