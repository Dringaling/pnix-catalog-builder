#!/usr/bin/env python3
"""Bước 05: Kiểm chứng taxonomy, làm sạch dữ liệu và xuất dist/void-official.tsv chuẩn 6 cột."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import re
import sqlite3
import sys
import tomllib

from common import DEFAULT_CATALOG, DEFAULT_DISTRO, ROOT_DIR, resolve_catalog_paths

ROOT = ROOT_DIR
DEFAULT_TAXONOMY = ROOT / "config" / "taxonomy.toml"

TSV_HEADER = ("name", "repo_id", "desc", "note", "tags", "repo_url", "long_desc")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def load_taxonomy_tags(path: Path) -> dict[str, str]:
    """Đọc toàn bộ tag hợp lệ từ config/taxonomy.toml (hỗ trợ cả [tags] phẳng và phân nhóm)."""
    if not path.exists():
        raise FileNotFoundError(f"Không tìm thấy file taxonomy: {path}")

    with path.open("rb") as f:
        data = tomllib.load(f)

    root = data.get("tags", data)
    tags: dict[str, str] = {}

    def walk(node: dict) -> None:
        for k, v in node.items():
            if isinstance(v, str):
                tags[k.strip()] = v.strip()
            elif isinstance(v, dict):
                walk(v)

    if isinstance(root, dict):
        walk(root)

    if not tags:
        raise ValueError(f"Không trích xuất được tag nào từ {path}")
    return tags


def sanitize_tsv_field(value: object) -> str:
    """Loại bỏ tab, xuống dòng, ký tự điều khiển và gom khoảng trắng thừa."""
    if value is None:
        return ""
    cleaned = CTRL_RE.sub(" ", str(value))
    return " ".join(cleaned.split())


def validate_tags(raw_tags: str, valid_tags: set[str], max_tags: int = 10) -> tuple[list[str], list[str]]:
    """Lọc trùng (giữ nguyên thứ tự ưu tiên) và tách tag hợp lệ / ngoài taxonomy."""
    kept: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()

    for token in (raw_tags or "").split(","):
        tag = sanitize_tsv_field(token).lower()
        if not tag:
            continue
        if tag in valid_tags:
            if tag not in seen:
                seen.add(tag)
                kept.append(tag)
        else:
            invalid.append(tag)

    return kept[:max_tags], invalid


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Bước 05: Validate tags theo taxonomy.toml và xuất dist/<distro>/<catalog>.tsv (6 cột)."
    )
    parser.add_argument("--distro", default=DEFAULT_DISTRO, help=f"Tên distro (mặc định: {DEFAULT_DISTRO})")
    parser.add_argument("--catalog", default=DEFAULT_CATALOG, help=f"Tên catalog (mặc định: {DEFAULT_CATALOG})")
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Đường dẫn SQLite (mặc định: build/<distro>/<catalog>/04_ai_tagged.db)",
    )
    parser.add_argument(
        "--taxonomy",
        type=Path,
        default=DEFAULT_TAXONOMY,
        help=f"Đường dẫn taxonomy.toml (mặc định: {DEFAULT_TAXONOMY})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="File TSV đầu ra (mặc định: dist/<distro>/<catalog>.tsv)",
    )
    parser.add_argument("--repo-id", default="void", help="Giá trị cột repo_id (mặc định: void)")
    parser.add_argument("--repo-url", default="", help="Giá trị cột repo_url (mặc định: rỗng cho repo chính thức)")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Trả về mã lỗi khác 0 nếu còn gói AI chưa xong (pending/need_search), có tag ngoài taxonomy hoặc gói giữ lại bị rỗng tag",
    )
    parser.add_argument(
        "--max-tags",
        type=int,
        default=10,
        help="Số tag tối đa trên mỗi gói (mặc định: 10)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    paths = resolve_catalog_paths(args.distro, args.catalog)
    db_path = args.db or paths.db_04_ai_tagged
    out_path = args.output or paths.dist_tsv

    if not db_path.exists():
        print(f"[Lỗi] Không tìm thấy database: {db_path}", file=sys.stderr)
        return 1

    try:
        taxonomy = load_taxonomy_tags(args.taxonomy)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"[Lỗi] Đọc taxonomy thất bại: {exc}", file=sys.stderr)
        return 1

    valid_tags = set(taxonomy.keys())
    rel_tax = args.taxonomy.relative_to(ROOT) if args.taxonomy.is_relative_to(ROOT) else args.taxonomy
    print(f"Đã nạp {len(valid_tags)} tag hợp lệ từ {rel_tax}")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        db_cols = {r["name"] for r in conn.execute("PRAGMA table_info(packages)").fetchall()}
        required_cols = {"pkg", "short_desc", "route", "tags"}
        missing_cols = sorted(required_cols - db_cols)
        if missing_cols:
            print(f"[Lỗi] Bảng packages thiếu cột bắt buộc: {', '.join(missing_cols)}", file=sys.stderr)
            return 1

        has_ai_status = "ai_status" in db_cols
        has_tag_source = "tag_source" in db_cols
        has_note = "note" in db_cols
        has_long_desc = "long_desc" in db_cols
        has_repo_id = "repo_id" in db_cols
        has_repo_url = "repo_url" in db_cols

        select_cols = ["pkg", "short_desc", "route", "tags"]
        if has_ai_status:
            select_cols.append("ai_status")
        if has_tag_source:
            select_cols.append("tag_source")
        if has_note:
            select_cols.append("note")
        if has_long_desc:
            select_cols.append("long_desc")
        if has_repo_id:
            select_cols.append("repo_id")
        if has_repo_url:
            select_cols.append("repo_url")

        order_clause = "pkg COLLATE BINARY ASC, repo_id COLLATE BINARY ASC" if has_repo_id else "pkg COLLATE BINARY ASC"
        rows = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM packages ORDER BY {order_clause}"
        ).fetchall()
    finally:
        conn.close()

    repo_id = sanitize_tsv_field(args.repo_id)
    repo_url = sanitize_tsv_field(args.repo_url)

    total_rows = len(rows)
    exported_lines: list[str] = []
    source_counter: Counter[str] = Counter()
    tag_counter: Counter[str] = Counter()
    invalid_tag_counter: Counter[str] = Counter()
    invalid_samples: list[tuple[str, list[str]]] = []

    dropped_rule = 0
    dropped_ai = 0
    skipped_unfinished_ai: list[str] = []
    unreviewed_auto = 0
    skipped_empty_tags: list[str] = []

    for row in rows:
        pkg = sanitize_tsv_field(row["pkg"])
        route = (row["route"] or "").strip()
        ai_status = (row["ai_status"] or "").strip() if has_ai_status else ""
        tag_source = (row["tag_source"] or "").strip() if has_tag_source else route

        # 1. Loại gói đã bị drop ở Bước 02/03
        if route not in ("ai", "auto"):
            dropped_rule += 1
            continue

        # 2. Loại gói bị AI đánh dấu drop (áp dụng cho cả route='ai' lẫn route='auto')
        if ai_status == "ai_dropped":
            dropped_ai += 1
            continue

        # 3. Xử lý gói chưa hoàn tất Bước 04
        if route == "ai" and ai_status != "done":
            skipped_unfinished_ai.append(f"{pkg}({ai_status or 'empty'})")
            continue

        if route == "auto" and ai_status != "done":
            # Nếu chưa rà --scope auto (hoặc còn need_search), giữ tag gốc từ Bước 03
            unreviewed_auto += 1
            effective_source = "auto"
        else:
            effective_source = tag_source or ("auto+ai" if route == "auto" else "ai")

        # 4. Validate tags theo taxonomy.toml
        clean_tags, bad_tags = validate_tags(row["tags"] or "", valid_tags, max_tags=args.max_tags)
        if bad_tags:
            for bt in bad_tags:
                invalid_tag_counter[bt] += 1
            if len(invalid_samples) < 10:
                invalid_samples.append((pkg, bad_tags))

        if not clean_tags:
            skipped_empty_tags.append(pkg)
            continue

        # 5. Export 7 columns: name, repo_id, desc, note, tags, repo_url, long_desc
        desc = sanitize_tsv_field(row["short_desc"])
        note = sanitize_tsv_field(row["note"]) if has_note else ""
        long_desc = sanitize_tsv_field(row["long_desc"]) if has_long_desc else ""
        row_repo_id = sanitize_tsv_field(row["repo_id"]) if has_repo_id else ""
        row_repo_url = sanitize_tsv_field(row["repo_url"]) if has_repo_url else ""
        record = (
            pkg,
            row_repo_id or repo_id,
            desc,
            note,
            ",".join(clean_tags),
            row_repo_url or repo_url,
            long_desc,
        )
        line = "\t".join(record)

        if line.count("\t") != len(TSV_HEADER) - 1:
            raise RuntimeError(f"Dòng TSV không đủ {len(TSV_HEADER)} cột ở gói '{pkg}'")

        exported_lines.append(line)
        source_counter[effective_source] += 1
        for t in clean_tags:
            tag_counter[t] += 1

    # Ghi atomic ra dist/<distro>/<catalog>.tsv (UTF-8, LF)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\t".join(TSV_HEADER) + "\n")
        for line in exported_lines:
            f.write(line + "\n")
    tmp_path.replace(out_path)

    # Báo cáo tổng kết
    rel_out = out_path.relative_to(ROOT) if out_path.is_relative_to(ROOT) else out_path
    unused_tags = sorted(valid_tags - set(tag_counter.keys()))

    print("\n================ BÁO CÁO XUẤT CATALOG (BƯỚC 05) ================")
    print(f"Tổng gói trong DB       : {total_rows:,}")
    print(f"  - Đã xuất ra TSV      : {len(exported_lines):,}  -> {rel_out}")
    for src_name, cnt in sorted(source_counter.items()):
        print(f"      * {src_name:<12}   : {cnt:,}")
    print(f"  - Bị loại bởi luật    : {dropped_rule:,}")
    print(f"  - Bị loại bởi AI      : {dropped_ai:,}")
    if skipped_unfinished_ai:
        sample = ", ".join(skipped_unfinished_ai[:8])
        print(f"  - [Cảnh báo] AI chưa xong (bỏ qua): {len(skipped_unfinished_ai):,} (vd: {sample})")
    if unreviewed_auto:
        print(f"  - [Lưu ý] Auto dùng tag gốc Bước 03: {unreviewed_auto:,}")
    if skipped_empty_tags:
        sample = ", ".join(skipped_empty_tags[:8])
        print(f"  - [Cảnh báo] Rỗng tag sau lọc (bỏ qua): {len(skipped_empty_tags):,} (vd: {sample})")

    print(f"\nĐộ phủ taxonomy         : {len(tag_counter)}/{len(valid_tags)} tag được dùng")
    if unused_tags:
        print(f"  - Tag chưa xuất hiện  : {', '.join(unused_tags)}")
    if invalid_tag_counter:
        top_bad = ", ".join(f"{k}({v})" for k, v in invalid_tag_counter.most_common(10))
        print(f"  - [Cảnh báo] Đã tước tag ngoài taxonomy: {sum(invalid_tag_counter.values())} lượt -> {top_bad}")
        for pkg, btags in invalid_samples[:5]:
            print(f"      * {pkg}: {', '.join(btags)}")

    top_tags = ", ".join(f"{k}({v})" for k, v in tag_counter.most_common(15))
    print(f"Top 15 tag phổ biến     : {top_tags}")
    print("================================================================")

    if args.strict and (skipped_unfinished_ai or invalid_tag_counter or skipped_empty_tags):
        print("[Strict] Thất bại do vẫn còn cảnh báo dữ liệu ở trên.", file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
