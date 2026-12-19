import argparse
from collections import Counter, defaultdict
from pathlib import Path
import re
import sys
import fnmatch

from common import (
    DEFAULT_CATALOG,
    DEFAULT_DISTRO,
    VOID_SRCPKGS,
    connect_db,
    hash_text,
    init_raw_schema,
    resolve_catalog_paths,
)

SCALAR_VAR_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.+)$")
VAR_EXP_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(%%|%|##|#|//|/)([^}]*))?\}"
)
BARE_VAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)\b")

SUBPKG_FN_RE = re.compile(r"^([A-Za-z0-9_.+-]+)_package\(\)\s*\{")
OTHER_FN_RE = re.compile(r"^[A-Za-z0-9_.+-]+\(\)\s*\{")
ASSIGN_RE = re.compile(
    r"^\s*(short_desc|homepage|build_style|depends|makedepends)(\+?=)(.*)$"
)
VER_OP_RE = re.compile(r"(>=|<=|>|<|=).*$")
VER_SUFFIX_RE = re.compile(r"-\$\{?version\}?.*$")
SKIP_SIBLING_SUFFIXES = ("-devel", "-dbg", "-debug", "-doc", "-docs", "-32bit", "-static")

def strip_bash_scalar(rhs: str) -> str:
    rhs = rhs.strip()
    if rhs and rhs[0] in ('"', "'"):
        q = rhs[0]
        end = find_unescaped(rhs[1:], q)
        return rhs[1 : 1 + end] if end != -1 else rhs[1:]
    return rhs.split("#", 1)[0].strip()

def expand_vars(text: str, env: dict[str, str]) -> str:
    def _repl_braced(m: re.Match) -> str:
        name, op, arg = m.group(1), m.group(2), m.group(3)
        if name not in env:
            return m.group(0)
        val = env[name]
        if not op:
            return val
        if op == "%":
            for i in range(len(val), -1, -1):
                if fnmatch.fnmatchcase(val[i:], arg):
                    return val[:i]
        elif op == "%%":
            for i in range(len(val) + 1):
                if fnmatch.fnmatchcase(val[i:], arg):
                    return val[:i]
        elif op == "#":
            for i in range(len(val) + 1):
                if fnmatch.fnmatchcase(val[:i], arg):
                    return val[i:]
        elif op == "##":
            for i in range(len(val), -1, -1):
                if fnmatch.fnmatchcase(val[:i], arg):
                    return val[i:]
        elif op in ("/", "//"):
            old, new = arg.split("/", 1) if "/" in arg else (arg, "")
            return val.replace(old, new) if op == "//" else val.replace(old, new, 1)
        return val

    out = VAR_EXP_RE.sub(_repl_braced, text)
    return BARE_VAR_RE.sub(lambda m: env.get(m.group(1), m.group(0)), out)

def find_unescaped(text: str, quote: str) -> int:
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == quote:
            return idx
    return -1


def normalize_ws(text: str) -> str:
    return " ".join(text.replace("\\\n", " ").split())


def clean_dep_tokens(raw: str, base_pkg: str) -> list[str]:
    text = raw.replace("${sourcepkg}", base_pkg).replace("$sourcepkg", base_pkg)
    text = text.replace("${pkgname}", base_pkg).replace("$pkgname", base_pkg)
    tokens: list[str] = []
    seen: set[str] = set()
    for tok in normalize_ws(text).split():
        if tok == "\\" or tok.startswith("#"):
            continue
        tok = VER_OP_RE.sub("", tok)
        tok = VER_SUFFIX_RE.sub("", tok)
        if not tok or "$" in tok or "/" in tok or tok.startswith("-"):
            continue
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def apply_field(
    pkg_data: dict,
    var: str,
    op: str,
    val: str,
    base_desc: str,
    vars_map: dict[str, str],
) -> None:
    if var == "short_desc":
        ref_desc = pkg_data["short_desc"] or base_desc
        env = {**vars_map, "short_desc": ref_desc}
        val = expand_vars(val, env)
        if op == "+=":
            pkg_data["short_desc"] = normalize_ws(f"{ref_desc}{val}")
        else:
            pkg_data["short_desc"] = normalize_ws(val)
    elif var in ("depends", "makedepends"):
        val = expand_vars(val, vars_map)
        if op == "+=":
            pkg_data[var] = f"{pkg_data[var]} {val}".strip()
        else:
            pkg_data[var] = val
    else:
        val = normalize_ws(expand_vars(val, vars_map))
        pkg_data[var] = f"{pkg_data[var]}{val}" if op == "+=" else val


def parse_template(template_path: Path, base_pkg: str) -> dict[str, dict]:
    records: dict[str, dict] = {
        base_pkg: {
            "pkg": base_pkg,
            "base_pkg": base_pkg,
            "is_subpkg": 0,
            "short_desc": "",
            "homepage": "",
            "build_style": "",
            "depends": "",
            "makedepends": "",
        }
    }

    # [1] Khởi tạo bảng biến cục bộ cho file template hiện tại
    vars_map: dict[str, str] = {
        "pkgname": base_pkg,
        "sourcepkg": base_pkg,
    }

    cur_pkg: str | None = base_pkg
    in_other_fn = False
    ml_var: str | None = None
    ml_op = "="
    ml_quote = ""
    ml_buf: list[str] = []

    with template_path.open("r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")

            if ml_var is not None:
                end_idx = find_unescaped(line, ml_quote)
                if end_idx != -1:
                    ml_buf.append(line[:end_idx])
                    if cur_pkg is not None:
                        # [3a] Truyền vars_map khi kết thúc chuỗi nhiều dòng
                        apply_field(
                            records[cur_pkg],
                            ml_var,
                            ml_op,
                            " ".join(ml_buf),
                            records[base_pkg]["short_desc"],
                            vars_map,
                        )
                    ml_var = None
                    ml_buf = []
                else:
                    ml_buf.append(line)
                continue

            if in_other_fn:
                if line.startswith("}"):
                    in_other_fn = False
                continue

            if cur_pkg != base_pkg and cur_pkg is not None and line.startswith("}"):
                cur_pkg = base_pkg
                continue

            m_sub = SUBPKG_FN_RE.match(line)
            if m_sub:
                sub_name = m_sub.group(1)
                cur_pkg = sub_name
                if sub_name not in records:
                    records[sub_name] = {
                        "pkg": sub_name,
                        "base_pkg": base_pkg,
                        "is_subpkg": 1,
                        "short_desc": records[base_pkg]["short_desc"],
                        "homepage": records[base_pkg]["homepage"],
                        "build_style": records[base_pkg]["build_style"],
                        "depends": "",
                        "makedepends": "",
                    }
                continue

            if OTHER_FN_RE.match(line):
                in_other_fn = True
                continue

            m_assign = ASSIGN_RE.match(line)
            if not m_assign:
                # [2] Không phải 5 trường chính -> nếu đang ở đầu file thì gom biến phụ
                # (vd: version=3.13.1, _series=${version%.*}, _desc="...")
                if cur_pkg == base_pkg:
                    m_var = SCALAR_VAR_RE.match(line)
                    if m_var:
                        k, v = m_var.group(1), m_var.group(2)
                        vars_map[k] = expand_vars(strip_bash_scalar(v), vars_map)
                continue

            if cur_pkg is None:
                continue

            var, op, rhs = m_assign.group(1), m_assign.group(2), m_assign.group(3).lstrip()
            if not rhs:
                continue

            if rhs[0] in ('"', "'"):
                quote = rhs[0]
                rest = rhs[1:]
                end_idx = find_unescaped(rest, quote)
                if end_idx != -1:
                    val = rest[:end_idx]
                    # [3b] Truyền vars_map cho giá trị 1 dòng có ngoặc kép/đơn
                    apply_field(
                        records[cur_pkg],
                        var,
                        op,
                        val,
                        records[base_pkg]["short_desc"],
                        vars_map,
                    )
                else:
                    ml_var, ml_op, ml_quote = var, op, quote
                    ml_buf = [rest]
            else:
                val = rhs.split("#", 1)[0].strip()
                # [3c] Truyền vars_map cho giá trị không có ngoặc
                apply_field(
                    records[cur_pkg],
                    var,
                    op,
                    val,
                    records[base_pkg]["short_desc"],
                    vars_map,
                )

    return records



def main() -> None:
    if not VOID_SRCPKGS.exists():
        print(f"Không tìm thấy thư mục: {VOID_SRCPKGS}", file=sys.stderr)
        sys.exit(1)

    base_dirs: list[Path] = []
    symlinks_by_base: dict[str, set[str]] = defaultdict(set)

    for entry in sorted(VOID_SRCPKGS.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.name == "removed-packages":
            continue
        if entry.is_symlink():
            target_name = Path(entry.readlink()).name
            symlinks_by_base[target_name].add(entry.name)
        elif entry.is_dir():
            base_dirs.append(entry)

    all_pkgs: dict[str, dict] = {}
    makedep_counter: Counter[str] = Counter()

    for bdir in base_dirs:
        tpl = bdir / "template"
        if not tpl.is_file():
            continue
        base_pkg = bdir.name
        parsed = parse_template(tpl, base_pkg)

        # Bổ sung các symlink sinh động không khai báo hàm *_package() tường minh
        base_rec = parsed[base_pkg]
        for sym_name in symlinks_by_base.get(base_pkg, ()):
            if sym_name not in parsed:
                parsed[sym_name] = {
                    "pkg": sym_name,
                    "base_pkg": base_pkg,
                    "is_subpkg": 1,
                    "short_desc": base_rec["short_desc"],
                    "homepage": base_rec["homepage"],
                    "build_style": base_rec["build_style"],
                    "depends": "",
                    "makedepends": "",
                }

        # Đếm makedepends 1 lần trên mỗi base_pkg
        base_makedeps = clean_dep_tokens(base_rec["makedepends"], base_pkg)
        base_rec["makedepends_list"] = base_makedeps
        for md in base_makedeps:
            makedep_counter[md] += 1

        for name, rec in parsed.items():
            rec["depends_list"] = clean_dep_tokens(rec["depends"], base_pkg)
            if "makedepends_list" not in rec:
                rec["makedepends_list"] = clean_dep_tokens(rec["makedepends"], base_pkg)
            all_pkgs[name] = rec

    # Đếm depends ngược và quan hệ hấp thụ cùng nguồn (sibling_dep_by)
    dep_counter: Counter[str] = Counter()
    sibling_refs: dict[str, set[str]] = defaultdict(set)

    for name, rec in all_pkgs.items():
        is_dev_or_aux = name.endswith(SKIP_SIBLING_SUFFIXES)
        for dep in rec["depends_list"]:
            dep_counter[dep] += 1
            if not is_dev_or_aux and dep != name and dep in all_pkgs:
                if all_pkgs[dep]["base_pkg"] == rec["base_pkg"]:
                    sibling_refs[dep].add(name)

    parser = argparse.ArgumentParser(description="Bước 01: Trích xuất metadata từ void-packages/srcpkgs.")
    parser.add_argument("--distro", default=DEFAULT_DISTRO, help=f"Tên distro (mặc định: {DEFAULT_DISTRO})")
    parser.add_argument("--catalog", default=DEFAULT_CATALOG, help=f"Tên catalog (mặc định: {DEFAULT_CATALOG})")
    parser.add_argument("--repo-id", default="void", help="Giá trị repo_id (mặc định: void)")
    args = parser.parse_args()
    paths = resolve_catalog_paths(args.distro, args.catalog)

    conn = connect_db(paths.db_01_raw)
    init_raw_schema(conn)

    rows = []
    for name in sorted(all_pkgs):
        rec = all_pkgs[name]
        desc = rec["short_desc"]
        rows.append(
            (
                name,
                args.repo_id,
                "",
                rec["base_pkg"],
                rec["is_subpkg"],
                desc,
                "",
                rec["homepage"],
                rec["build_style"],
                " ".join(rec["depends_list"]),
                " ".join(rec["makedepends_list"]),
                dep_counter.get(name, 0),
                makedep_counter.get(name, 0),
                ",".join(sorted(sibling_refs.get(name, ()))),
                hash_text(desc),
            )
        )

    with conn:
        conn.executemany(
            """
            INSERT INTO packages (
                pkg, repo_id, repo_url, base_pkg, is_subpkg, short_desc, long_desc,
                homepage, build_style, depends, makedepends, depends_ref_count,
                makedepends_ref_count, sibling_dep_by, desc_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    conn.close()
    print(f"Đã trích xuất {len(rows)} gói vào {paths.db_01_raw}")


if __name__ == "__main__":
    main()
