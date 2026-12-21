#!/usr/bin/env python3
"""Ingest a 7-column package TSV (name, repo_id, desc, note, tags, repo_url, long_desc) into 03_auto_tagged.db."""

from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
import sys

from common import DEFAULT_DISTRO, ROOT_DIR, hash_text, resolve_catalog_paths


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert file TSV 6 cột sang SQLite 03_auto_tagged.db (PK=(pkg, repo_id)) cho Bước 04."
    )
    parser.add_argument("--distro", default=DEFAULT_DISTRO, help=f"Tên distro (mặc định: {DEFAULT_DISTRO})")
    parser.add_argument("--catalog", required=True, help="Tên catalog (vd: void-community, mint-extra)")
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="File TSV đầu vào (mặc định: input/<distro>/<catalog>.tsv)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="File SQLite đầu ra (mặc định: build/<distro>/<catalog>/03_auto_tagged.db)",
    )
    parser.add_argument(
        "--default-repo-id",
        default="",
        help="Giá trị repo_id dự phòng nếu cột repo_id trong TSV bị trống",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    paths = resolve_catalog_paths(args.distro, args.catalog)
    in_path = args.input or paths.input_tsv
    out_db = args.output or paths.db_03_auto_tagged

    if not in_path.exists():
        print(f"[Lỗi] Không tìm thấy file đầu vào: {in_path}", file=sys.stderr)
        return 1

    with in_path.open("r", encoding="utf-8") as f:
        raw_lines = [line.rstrip("\r\n") for line in f if line.strip()]

    if not raw_lines:
        print(f"[Lỗi] File TSV rỗng: {in_path}", file=sys.stderr)
        return 1

    header = raw_lines[0].split("\t")
    col_idx = {name.strip(): idx for idx, name in enumerate(header)}
    if "name" not in col_idx or "desc" not in col_idx:
        print(f"[Lỗi] Header TSV thiếu cột 'name' hoặc 'desc': {header}", file=sys.stderr)
        return 1

    def get_col(parts: list[str], name: str) -> str:
        idx = col_idx.get(name)
        if idx is None or idx >= len(parts):
            return ""
        return parts[idx].strip()

    rows: list[tuple] = []
    seen_keys: set[tuple[str, str]] = set()
    dup_pairs: list[str] = []

    for line_no, line in enumerate(raw_lines[1:], start=2):
        if line.startswith("#"):
            continue
        parts = line.split("\t")
        pkg = get_col(parts, "name")
        if not pkg:
            continue
        repo_id = get_col(parts, "repo_id") or args.default_repo_id
        key = (pkg, repo_id)
        if key in seen_keys:
            dup_pairs.append(f"{pkg}@{repo_id} (dòng {line_no})")
            continue
        seen_keys.add(key)

        short_desc = get_col(parts, "desc")
        note = get_col(parts, "note")
        repo_url = get_col(parts, "repo_url")
        long_desc = get_col(parts, "long_desc")
        desc_hash = hash_text(short_desc)

        rows.append(
            (
                pkg,
                repo_id,
                repo_url,
                pkg,          # base_pkg
                0,            # is_subpkg
                short_desc,
                note,
                long_desc,
                "",           # homepage
                "",           # build_style
                "",           # depends
                "",           # makedepends
                0,            # depends_ref_count
                0,            # makedepends_ref_count
                "",           # sibling_dep_by
                desc_hash,
                "ai",         # route: đẩy toàn bộ sang AI gắn tag
                "",           # drop_reason
                "",           # auto_rule
                "",           # tags: bỏ tags cũ (vd tên repo) để AI gắn sạch từ đầu
                "",           # tag_source
                "",           # ai_status
                "",           # ai_model
            )
        )

    out_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = out_db.with_suffix(".db.tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    conn = sqlite3.connect(tmp_db)
    try:
        conn.execute(
            """
            CREATE TABLE packages (
                pkg                   TEXT NOT NULL,
                repo_id               TEXT NOT NULL DEFAULT '',
                repo_url              TEXT NOT NULL DEFAULT '',
                base_pkg              TEXT NOT NULL,
                is_subpkg             INTEGER NOT NULL,
                short_desc            TEXT NOT NULL DEFAULT '',
                note                  TEXT NOT NULL DEFAULT '',
                long_desc             TEXT NOT NULL DEFAULT '',
                homepage              TEXT NOT NULL DEFAULT '',
                build_style           TEXT NOT NULL DEFAULT '',
                depends               TEXT NOT NULL DEFAULT '',
                makedepends           TEXT NOT NULL DEFAULT '',
                depends_ref_count     INTEGER NOT NULL DEFAULT 0,
                makedepends_ref_count INTEGER NOT NULL DEFAULT 0,
                sibling_dep_by        TEXT NOT NULL DEFAULT '',
                desc_hash             TEXT NOT NULL DEFAULT '',
                route                 TEXT NOT NULL DEFAULT '',
                drop_reason           TEXT NOT NULL DEFAULT '',
                auto_rule             TEXT NOT NULL DEFAULT '',
                tags                  TEXT NOT NULL DEFAULT '',
                tag_source            TEXT NOT NULL DEFAULT '',
                ai_status             TEXT NOT NULL DEFAULT '',
                ai_model              TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (pkg, repo_id)
            )
            """
        )
        conn.execute("CREATE INDEX idx_packages_base ON packages(base_pkg)")
        conn.execute("CREATE INDEX idx_packages_route ON packages(route)")
        conn.execute("CREATE INDEX idx_packages_ai_status ON packages(ai_status)")
        with conn:
            conn.executemany(
                """
                INSERT INTO packages (
                    pkg, repo_id, repo_url, base_pkg, is_subpkg, short_desc, note, long_desc,
                    homepage, build_style, depends, makedepends, depends_ref_count,
                    makedepends_ref_count, sibling_dep_by, desc_hash, route, drop_reason,
                    auto_rule, tags, tag_source, ai_status, ai_model
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
    finally:
        conn.close()

    tmp_db.replace(out_db)
    rel_out = out_db.relative_to(ROOT_DIR) if out_db.is_relative_to(ROOT_DIR) else out_db
    print(f"Đã nạp {len(rows):,} gói (PK=(pkg, repo_id)) từ {in_path.name} -> {rel_out}")
    if dup_pairs:
        sample = ", ".join(dup_pairs[:10])
        print(f"[Cảnh báo] Bỏ qua {len(dup_pairs)} cặp (pkg, repo_id) trùng (giữ bản đầu): {sample}")
    else:
        print("Kiểm tra trùng cặp (pkg, repo_id): 0 trùng.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
