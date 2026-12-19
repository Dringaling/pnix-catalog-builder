import argparse
from collections import Counter
import re
import sys

from common import DEFAULT_CATALOG, DEFAULT_DISTRO, clone_db, load_toml, resolve_catalog_paths


def main() -> None:
    parser = argparse.ArgumentParser(description="Bước 03: Tự sinh tags từ rules.toml.")
    parser.add_argument("--distro", default=DEFAULT_DISTRO, help=f"Tên distro (mặc định: {DEFAULT_DISTRO})")
    parser.add_argument("--catalog", default=DEFAULT_CATALOG, help=f"Tên catalog (mặc định: {DEFAULT_CATALOG})")
    args = parser.parse_args()
    paths = resolve_catalog_paths(args.distro, args.catalog)

    taxonomy = load_toml(paths.taxonomy_toml)
    valid_tags = set(taxonomy["tags"].keys())

    rules = load_toml(paths.rules_toml)
    compiled_rules: list[tuple[str, re.Pattern[str], list[str]]] = []

    # Kiểm lỗi sớm: chặn mọi tag sai chính tả trong rules.toml
    for r in rules["auto_tags"]["rules"]:
        unknown = [t for t in r["tags"] if t not in valid_tags]
        if unknown:
            print(
                f"Lỗi cấu hình: rule '{r['name']}' chứa tag không có trong taxonomy.toml: {unknown}",
                file=sys.stderr,
            )
            sys.exit(1)
        compiled_rules.append((r["name"], re.compile(r["pattern"]), list(r["tags"])))

    conn = clone_db(paths.db_02_classified, paths.db_03_auto_tagged)
    conn.executescript(
        """
        ALTER TABLE packages ADD COLUMN tags TEXT NOT NULL DEFAULT '';
        ALTER TABLE packages ADD COLUMN tag_source TEXT NOT NULL DEFAULT '';
        """
    )

    auto_rows = conn.execute(
        "SELECT pkg FROM packages WHERE route = 'auto' ORDER BY pkg"
    ).fetchall()

    updates: list[tuple[str, str, str]] = []
    tag_combo_counts: Counter[str] = Counter()
    unmatched: list[str] = []

    for row in auto_rows:
        pkg: str = row["pkg"]
        collected: list[str] = []
        seen: set[str] = set()

        for _name, rx, rule_tags in compiled_rules:
            if rx.search(pkg):
                for t in rule_tags:
                    if t not in seen:
                        seen.add(t)
                        collected.append(t)

        if not collected:
            unmatched.append(pkg)
            continue

        tags_str = ",".join(collected)
        tag_combo_counts[tags_str] += 1
        updates.append((tags_str, "auto", pkg))

    with conn:
        conn.executemany(
            "UPDATE packages SET tags = ?, tag_source = ? WHERE pkg = ?",
            updates,
        )
    conn.close()

    print(f"Đã auto-tag {len(updates)}/{len(auto_rows)} gói vào {paths.db_03_auto_tagged}")
    if unmatched:
        print(f"Cảnh báo: {len(unmatched)} gói route='auto' không khớp rule nào: {unmatched[:10]}")

    print("\nPhân bố tổ hợp tags (auto):")
    for combo, count in tag_combo_counts.most_common():
        print(f"  {combo:<20} {count}")


if __name__ == "__main__":
    main()
