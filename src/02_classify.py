import argparse
import re
from collections import Counter

from common import DEFAULT_CATALOG, DEFAULT_DISTRO, clone_db, load_toml, resolve_catalog_paths


def main() -> None:
    parser = argparse.ArgumentParser(description="Bước 02: Phân luồng drop / auto / ai.")
    parser.add_argument("--distro", default=DEFAULT_DISTRO, help=f"Tên distro (mặc định: {DEFAULT_DISTRO})")
    parser.add_argument("--catalog", default=DEFAULT_CATALOG, help=f"Tên catalog (mặc định: {DEFAULT_CATALOG})")
    args = parser.parse_args()
    paths = resolve_catalog_paths(args.distro, args.catalog)

    rules = load_toml(paths.rules_toml)
    keep_cfg = rules["keep"]
    drop_cfg = rules["drop"]
    auto_rules = [
        (r["name"], re.compile(r["pattern"]))
        for r in rules["auto_tags"]["rules"]
    ]

    keep_exact = set(keep_cfg["exact"])
    keep_prefixes = tuple(keep_cfg["prefixes"])
    keep_suffixes = tuple(keep_cfg["suffixes"])

    drop_suffixes = tuple(drop_cfg["suffixes"])
    drop_subpkg_suffixes = tuple(drop_cfg["subpkg_suffixes"])
    drop_prefixes = tuple(drop_cfg["prefixes"])
    drop_regexes = [re.compile(p) for p in drop_cfg["regexes"]]
    obsolete_re = re.compile(drop_cfg["obsolete_desc_regex"], re.IGNORECASE)
    lib_desc_re = re.compile(drop_cfg["lib_desc_regex"], re.IGNORECASE)
    common_base_re = re.compile(drop_cfg["common_base_desc_regex"], re.IGNORECASE)
    min_devel_refs = int(drop_cfg["min_devel_makedepends"])

    conn = clone_db(paths.db_01_raw, paths.db_02_classified)
    conn.executescript(
        """
        ALTER TABLE packages ADD COLUMN route TEXT NOT NULL DEFAULT '';
        ALTER TABLE packages ADD COLUMN drop_reason TEXT NOT NULL DEFAULT '';
        ALTER TABLE packages ADD COLUMN auto_rule TEXT NOT NULL DEFAULT '';
        CREATE INDEX idx_packages_route ON packages(route);
        """
    )

    rows = conn.execute("SELECT * FROM packages").fetchall()
    by_pkg = {r["pkg"]: r for r in rows}
    sibling_counts = Counter(r["base_pkg"] for r in rows)

    updates: list[tuple[str, str, str, str]] = []

    for r in rows:
        pkg: str = r["pkg"]
        base_pkg: str = r["base_pkg"]
        is_subpkg: bool = bool(r["is_subpkg"])
        desc: str = r["short_desc"]
        dep_refs: int = r["depends_ref_count"]
        mdep_refs: int = r["makedepends_ref_count"]
        sibling_dep_by: str = r["sibling_dep_by"]

        # 0. Kiểm tra whitelist giữ lại
        is_kept = (
            pkg in keep_exact
            or pkg.startswith(keep_prefixes)
            or pkg.endswith(keep_suffixes)
        )

        # 1. Luôn loại gói lỗi thời / chuyển tiếp
        if obsolete_re.search(desc):
            updates.append(("drop", "obsolete_desc", "", pkg))
            continue

        # 2. Xử lý riêng nhóm *-devel trước các luật drop khác
        if pkg.endswith("-devel") and not is_kept:
            if mdep_refs >= min_devel_refs:
                updates.append(("auto", "", "devel", pkg))
            else:
                updates.append(("drop", "low_use_devel", "", pkg))
            continue

        # 3. Các luật DROP tĩnh (bỏ qua nếu nằm trong [keep])
        if not is_kept:
            if pkg.endswith(drop_suffixes):
                updates.append(("drop", "tech_suffix", "", pkg))
                continue

            if is_subpkg and pkg.endswith(drop_subpkg_suffixes):
                updates.append(("drop", "subpkg_aux_suffix", "", pkg))
                continue

            if any(rx.match(pkg) for rx in drop_regexes):
                updates.append(("drop", "locale_regex", "", pkg))
                continue

            if pkg.startswith(drop_prefixes):
                updates.append(("drop", "lang_or_cross_prefix", "", pkg))
                continue

            # Gói con bắt đầu bằng lib* (vd: libcurl, libvlc, libzstd)
            if is_subpkg and pkg.startswith("lib"):
                updates.append(("drop", "subpkg_lib", "", pkg))
                continue

            # Bị gói anh em cùng template phụ thuộc trực tiếp
            if is_subpkg and sibling_dep_by:
                updates.append(("drop", "sibling_absorbed", "", pkg))
                continue

            # Gói gốc nhưng thực chất là phần common dùng chung cho các gói con (vd: fcitx5-gtk)
            if not is_subpkg and sibling_counts[base_pkg] > 1 and common_base_re.search(desc):
                updates.append(("drop", "base_common_pkg", "", pkg))
                continue

            # Thư viện thuần python3-* (chỉ loại khi có gói khác phụ thuộc VÀ desc rõ là library/binding)
            if pkg.startswith("python3-") and dep_refs > 0 and lib_desc_re.search(desc):
                updates.append(("drop", "python3_lib", "", pkg))
                continue

            # Thư viện C/C++ thuần: có gói con X-devel tồn tại VÀ (bắt đầu bằng lib hoặc desc là library)
            has_devel = f"{pkg}-devel" in by_pkg
            if not is_subpkg and has_devel:
                if pkg.startswith("lib") or lib_desc_re.search(desc):
                    updates.append(("drop", "runtime_library", "", pkg))
                    continue

        # 4. Định tuyến sang AUTO nếu khớp quy tắc auto_tags
        matched_auto = ""
        for rule_name, rx in auto_rules:
            if rx.search(pkg):
                matched_auto = rule_name
                break

        if matched_auto:
            updates.append(("auto", "", matched_auto, pkg))
        else:
            updates.append(("ai", "", "", pkg))

    with conn:
        conn.executemany(
            "UPDATE packages SET route = ?, drop_reason = ?, auto_rule = ? WHERE pkg = ?",
            updates,
        )
    conn.close()
    print(f"Đã phân luồng {len(updates)} gói vào {paths.db_02_classified}")


if __name__ == "__main__":
    main()
