#!/usr/bin/env python3
"""Script migrate 1 lần sang layout đa distro và schema PRIMARY KEY (pkg, repo_id).

Thao tác an toàn (idempotent, giữ nguyên mtime của DB):
1. Copy config/rules.toml -> config/void/rules.toml (nếu chưa có).
2. Move dist/void-official.tsv -> dist/void/void-official.tsv (nếu còn ở gốc).
3. Chuyển cache/ai_tags.void-official.jsonl -> cache/void/ai_tags.void-official.jsonl
   và bổ sung "repo_id": "void" cho từng dòng.
4. Rebuild bảng packages trong build/void/void-official/0*.db thêm cột
   repo_id ('void'), repo_url (''), long_desc ('') và PRIMARY KEY (pkg, repo_id).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent


def migrate_config_rules() -> None:
    src = ROOT / "config" / "rules.toml"
    dst = ROOT / "config" / "void" / "rules.toml"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.exists() and not dst.exists():
        shutil.copy2(src, dst)
        print(f"[config] Copied {src.relative_to(ROOT)} -> {dst.relative_to(ROOT)}")
    elif dst.exists():
        print(f"[config] Already exists: {dst.relative_to(ROOT)}")
    else:
        print(f"[config] WARN: missing {src.relative_to(ROOT)}", file=sys.stderr)


def migrate_dist() -> None:
    src = ROOT / "dist" / "void-official.tsv"
    dst = ROOT / "dist" / "void" / "void-official.tsv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.exists() and not dst.exists():
        st = src.stat()
        shutil.move(str(src), str(dst))
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        print(f"[dist] Moved {src.relative_to(ROOT)} -> {dst.relative_to(ROOT)}")
    elif dst.exists():
        print(f"[dist] Already exists: {dst.relative_to(ROOT)}")


def migrate_ai_cache(default_repo_id: str = "void") -> None:
    old_src = ROOT / "cache" / "ai_tags.void-official.jsonl"
    dst = ROOT / "cache" / "void" / "ai_tags.void-official.jsonl"
    dst.parent.mkdir(parents=True, exist_ok=True)

    target_in = old_src if old_src.exists() else dst
    if not target_in.exists():
        print(f"[cache] Missing {old_src.relative_to(ROOT)} and {dst.relative_to(ROOT)}, skip.")
        return

    lines_out: list[str] = []
    added_repo_id = 0
    with target_in.open("r", encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            item = json.loads(raw)
            if not item.get("repo_id"):
                item["repo_id"] = default_repo_id
                added_repo_id += 1
            ordered = {
                "pkg": item["pkg"],
                "repo_id": item["repo_id"],
                "desc_hash": item["desc_hash"],
                "ai_status": item["ai_status"],
                "tags": item.get("tags", ""),
                "ai_model": item.get("ai_model", ""),
            }
            lines_out.append(json.dumps(ordered, ensure_ascii=False))

    tmp = dst.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        for line in lines_out:
            f.write(line + "\n")
    tmp.replace(dst)

    if old_src.exists() and old_src != dst:
        old_src.unlink()
    print(
        f"[cache] Migrated {len(lines_out):,} lines -> {dst.relative_to(ROOT)} "
        f"(added repo_id='{default_repo_id}' to {added_repo_id:,} lines)"
    )


def has_composite_pk(conn: sqlite3.Connection) -> bool:
    info = conn.execute("PRAGMA table_info(packages)").fetchall()
    pk_cols = [r[1] for r in sorted((r for r in info if r[5] > 0), key=lambda r: r[5])]
    return pk_cols == ["pkg", "repo_id"]


def migrate_db(db_path: Path, default_repo_id: str = "void") -> None:
    if not db_path.exists():
        print(f"[db] Missing {db_path.relative_to(ROOT)}, skip.")
        return

    st = db_path.stat()
    orig_times = (st.st_atime_ns, st.st_mtime_ns)

    conn = sqlite3.connect(db_path)
    try:
        cols_info = conn.execute("PRAGMA table_info(packages)").fetchall()
        existing_cols = [r[1] for r in cols_info]
        before_count = conn.execute("SELECT COUNT(*) FROM packages").fetchone()[0]

        if has_composite_pk(conn) and "repo_url" in existing_cols and "long_desc" in existing_cols:
            print(f"[db] Already migrated: {db_path.relative_to(ROOT)} ({before_count:,} rows)")
            return

        # Giữ nguyên các index hiện có trên bảng packages để tạo lại sau
        old_indexes = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='packages' AND sql IS NOT NULL"
        ).fetchall()

        col_defs: list[str] = []
        for _cid, name, ctype, notnull, dflt, _pk in cols_info:
            if name == "repo_id":
                col_defs.append(f"repo_id TEXT NOT NULL DEFAULT '{default_repo_id}'")
                continue
            parts = [name, ctype or "TEXT"]
            if notnull:
                parts.append("NOT NULL")
            if dflt is not None:
                parts.append(f"DEFAULT {dflt}")
            col_defs.append(" ".join(parts))

        if "repo_id" not in existing_cols:
            col_defs.append(f"repo_id TEXT NOT NULL DEFAULT '{default_repo_id}'")
        if "repo_url" not in existing_cols:
            col_defs.append("repo_url TEXT NOT NULL DEFAULT ''")
        if "long_desc" not in existing_cols:
            col_defs.append("long_desc TEXT NOT NULL DEFAULT ''")

        col_defs.append("PRIMARY KEY (pkg, repo_id)")

        select_exprs = []
        target_cols = []
        for _cid, name, *_ in cols_info:
            target_cols.append(name)
            if name == "repo_id":
                select_exprs.append(f"COALESCE(NULLIF(repo_id, ''), '{default_repo_id}')")
            else:
                select_exprs.append(name)

        if "repo_id" not in existing_cols:
            target_cols.append("repo_id")
            select_exprs.append(f"'{default_repo_id}'")
        if "repo_url" not in existing_cols:
            target_cols.append("repo_url")
            select_exprs.append("''")
        if "long_desc" not in existing_cols:
            target_cols.append("long_desc")
            select_exprs.append("''")

        with conn:
            conn.execute("DROP TABLE IF EXISTS packages_new")
            conn.execute(f"CREATE TABLE packages_new ({', '.join(col_defs)})")
            conn.execute(
                f"INSERT INTO packages_new ({', '.join(target_cols)}) "
                f"SELECT {', '.join(select_exprs)} FROM packages"
            )
            after_count = conn.execute("SELECT COUNT(*) FROM packages_new").fetchone()[0]
            if after_count != before_count:
                raise RuntimeError(
                    f"Row count mismatch on {db_path.name}: before={before_count}, after={after_count}"
                )
            conn.execute("DROP TABLE packages")
            conn.execute("ALTER TABLE packages_new RENAME TO packages")
            for (idx_sql,) in old_indexes:
                conn.execute(idx_sql)
    finally:
        conn.close()

    os.utime(db_path, ns=orig_times)
    print(f"[db] Migrated {db_path.relative_to(ROOT)}: {before_count:,} rows, PK=(pkg, repo_id), mtime preserved")


def main() -> int:
    migrate_config_rules()
    migrate_dist()
    migrate_ai_cache(default_repo_id="void")

    official_dir = ROOT / "build" / "void" / "void-official"
    for name in ("01_raw.db", "02_classified.db", "03_auto_tagged.db", "04_ai_tagged.db"):
        migrate_db(official_dir / name, default_repo_id="void")

    print("\nMigration completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
