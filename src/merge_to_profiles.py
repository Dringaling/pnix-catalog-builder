#!/usr/bin/env python3
"""Merge catalog TSV từ pnix-catalog-builder/dist/<distro>/ vào pnix-profiles/catalog/<distro>/.

Quy tắc merge theo khóa định danh (pkg, repo_id):
1. Chưa có trong pnix-profiles: thêm mới (lọc tag theo taxonomy.toml).
2. Trùng hoàn toàn (desc, tags, repo_url, long_desc): bỏ qua.
3. Trùng (pkg, repo_id) nhưng khác tags hoặc desc:
   - tags: gộp union (giữ thứ tự pnix-profiles trước, thêm tag mới từ builder, không bỏ bớt tag hợp lệ).
   - desc: nếu cả 2 khác rỗng và khác nhau, gửi đầy đủ 2 bản ghi cho local LM Studio AI
           chọn desc rõ nghĩa hơn (mặc định ưu tiên pnix-profiles nếu AI lỗi).
   - repo_url / long_desc: giữ bản pnix-profiles nếu đã có, bù từ builder nếu trống.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
import tomllib

import httpx

from common import DEFAULT_CATALOG, DEFAULT_DISTRO, ROOT_DIR, resolve_catalog_paths

TSV_HEADER = ("pkg", "desc", "repo_id", "tags", "repo_url", "long_desc")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass
class PkgRecord:
    pkg: str
    desc: str
    repo_id: str
    tags: str
    repo_url: str
    long_desc: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.pkg, self.repo_id)

    def as_dict(self) -> dict[str, str]:
        return {
            "pkg": self.pkg,
            "desc": self.desc,
            "repo_id": self.repo_id,
            "tags": self.tags,
            "repo_url": self.repo_url,
            "long_desc": self.long_desc,
        }

    def to_tsv_line(self) -> str:
        return "\t".join(
            (
                sanitize(self.pkg),
                sanitize(self.desc),
                sanitize(self.repo_id),
                sanitize(self.tags),
                sanitize(self.repo_url),
                sanitize(self.long_desc),
            )
        )


def sanitize(value: object) -> str:
    if value is None:
        return ""
    return " ".join(CTRL_RE.sub(" ", str(value)).split())


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def load_taxonomy_tags(path: Path) -> set[str]:
    with path.open("rb") as f:
        data = tomllib.load(f)
    root = data.get("tags", data)
    tags: set[str] = set()

    def walk(node: dict) -> None:
        for k, v in node.items():
            if isinstance(v, str):
                tags.add(k.strip().lower())
            elif isinstance(v, dict):
                walk(v)

    if isinstance(root, dict):
        walk(root)
    if not tags:
        raise ValueError(f"Không đọc được tag nào từ taxonomy: {path}")
    return tags


def clean_and_union_tags(
    profiles_tags: str,
    builder_tags: str,
    valid_tags: set[str],
) -> tuple[str, list[str], list[str]]:
    """Trả về (merged_tags_csv, dropped_invalid_tags, newly_added_tags)."""
    merged: list[str] = []
    seen: set[str] = set()
    invalid: list[str] = []
    added: list[str] = []

    for tok in (profiles_tags or "").split(","):
        t = sanitize(tok).lower()
        if not t:
            continue
        if t in valid_tags:
            if t not in seen:
                seen.add(t)
                merged.append(t)
        else:
            invalid.append(t)

    for tok in (builder_tags or "").split(","):
        t = sanitize(tok).lower()
        if not t:
            continue
        if t in valid_tags:
            if t not in seen:
                seen.add(t)
                merged.append(t)
                added.append(t)
        else:
            invalid.append(t)

    return ",".join(merged), invalid, added


def read_tsv(path: Path) -> dict[tuple[str, str], PkgRecord]:
    records: dict[tuple[str, str], PkgRecord] = {}
    if not path.exists():
        return records
    with path.open("r", encoding="utf-8") as f:
        lines = [line.rstrip("\r\n") for line in f if line.strip()]
    if not lines:
        return records
    header = tuple(h.strip() for h in lines[0].split("\t"))
    if header != TSV_HEADER:
        raise ValueError(f"Header không hợp lệ ở {path}: {header} (cần {TSV_HEADER})")
    for line_no, line in enumerate(lines[1:], start=2):
        if line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 6:
            raise ValueError(f"Dòng {line_no} ở {path} có {len(parts)} cột (cần 6)")
        rec = PkgRecord(
            pkg=sanitize(parts[0]),
            desc=sanitize(parts[1]),
            repo_id=sanitize(parts[2]),
            tags=sanitize(parts[3]),
            repo_url=sanitize(parts[4]),
            long_desc=sanitize(parts[5]),
        )
        if not rec.pkg:
            continue
        if rec.key in records:
            print(f"[Cảnh báo] Trùng khóa {rec.key} trong {path.name} (dòng {line_no}), giữ bản đầu.", file=sys.stderr)
            continue
        records[rec.key] = rec
    return records


DESC_SYSTEM_PROMPT = (
    "You compare two catalog descriptions for the same Linux package and decide which `desc` "
    "to keep for end-user search and readability.\n"
    "Rules:\n"
    "- Return strict JSON matching the schema: {\"choice\": \"profiles\" | \"builder\", \"reason\": \"short reason\"}.\n"
    "- The `profiles` record is from `pnix-profiles`, which is often hand-curated by maintainers and "
    "tends to be clearer and more user-friendly (e.g. \"Productivity suite compatible with Microsoft Office\" "
    "is better than \"Productivity suite\").\n"
    "- Choose `profiles` when it is clearer, more informative, equally accurate, or only differs in minor wording.\n"
    "- Choose `builder` ONLY when `profiles` is clearly wrong, truncated, obsolete, misleading, or significantly less informative.\n"
    "- Output JSON only."
)

DESC_SCHEMA = {
    "name": "desc_merge_choice",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "choice": {"type": "string", "enum": ["profiles", "builder"]},
            "reason": {"type": "string"},
        },
        "required": ["choice", "reason"],
        "additionalProperties": False,
    },
}


def ask_ai_pick_desc(
    client: httpx.Client,
    base_url: str,
    model: str,
    timeout: float,
    reasoning_effort: str,
    prof_rec: PkgRecord,
    build_rec: PkgRecord,
) -> tuple[str, str]:
    payload = {
        "model": model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": DESC_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "profiles": prof_rec.as_dict(),
                        "builder": build_rec.as_dict(),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            },
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": DESC_SCHEMA,
        },
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    resp = client.post(f"{base_url}/v1/chat/completions", json=payload, timeout=timeout)
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"].strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if len(lines) >= 3:
            content = "\n".join(lines[1:-1]).strip()
    data = json.loads(content)
    choice = data.get("choice", "profiles")
    if choice not in ("profiles", "builder"):
        choice = "profiles"
    return choice, sanitize(data.get("reason", ""))


def write_tsv_atomic(path: Path, records: dict[tuple[str, str], PkgRecord]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\t".join(TSV_HEADER) + "\n")
        for key in sorted(records.keys()):
            line = records[key].to_tsv_line()
            if line.count("\t") != 5:
                raise RuntimeError(f"Dòng TSV không đủ 6 cột ở {key}")
            f.write(line + "\n")
    tmp.replace(path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Merge dist/<distro>/<catalog>.tsv vào pnix-profiles/catalog/<distro>/<catalog>.tsv."
    )
    parser.add_argument("--distro", default=DEFAULT_DISTRO, help=f"Tên distro (mặc định: {DEFAULT_DISTRO})")
    parser.add_argument("--catalog", default=DEFAULT_CATALOG, help=f"Tên catalog (mặc định: {DEFAULT_CATALOG})")
    parser.add_argument("--src", type=Path, default=None, help="TSV nguồn từ builder (mặc định: dist/<distro>/<catalog>.tsv)")
    parser.add_argument(
        "--dst",
        type=Path,
        default=None,
        help="TSV đích trong pnix-profiles (mặc định: ../pnix-profiles/catalog/<distro>/<catalog>.tsv)",
    )
    parser.add_argument(
        "--taxonomy",
        type=Path,
        default=None,
        help="File taxonomy.toml (mặc định: ../pnix-profiles/catalog/taxonomy.toml)",
    )
    parser.add_argument("--env", type=Path, default=ROOT_DIR / "provider.env", help="Đường dẫn provider.env")
    parser.add_argument("--concurrency", type=int, default=0, help="Số request AI song song khi chọn desc")
    parser.add_argument("--dry-run", action="store_true", help="Chỉ phân tích & in báo cáo, không ghi file đích")
    parser.add_argument("--no-ai", action="store_true", help="Không gọi AI (giữ nguyên desc của pnix-profiles khi xung đột)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    paths = resolve_catalog_paths(args.distro, args.catalog)
    profiles_root = ROOT_DIR.parent / "pnix-profiles"

    src_path = args.src or paths.dist_tsv
    dst_path = args.dst or (profiles_root / "catalog" / args.distro / f"{args.catalog}.tsv")
    tax_path = args.taxonomy or (profiles_root / "catalog" / "taxonomy.toml")
    if not tax_path.exists():
        tax_path = paths.taxonomy_toml

    if not src_path.exists():
        print(f"[Lỗi] Không tìm thấy file nguồn: {src_path}", file=sys.stderr)
        return 1
    if not tax_path.exists():
        print(f"[Lỗi] Không tìm thấy taxonomy: {tax_path}", file=sys.stderr)
        return 1

    valid_tags = load_taxonomy_tags(tax_path)
    src_records = read_tsv(src_path)
    dst_records = read_tsv(dst_path)

    print(f"Nguồn   : {src_path} ({len(src_records):,} dòng)")
    print(f"Đích    : {dst_path} ({len(dst_records):,} dòng)")
    print(f"Taxonomy: {tax_path} ({len(valid_tags)} tag)")

    merged = dict(dst_records)
    added_count = 0
    skipped_identical = 0
    tags_merged_count = 0
    filled_meta_count = 0
    invalid_tags_dropped: list[str] = []
    desc_conflicts: list[tuple[tuple[str, str], PkgRecord, PkgRecord]] = []

    for key, srec in src_records.items():
        if key not in dst_records:
            clean_tags, bad, _ = clean_and_union_tags("", srec.tags, valid_tags)
            if bad:
                invalid_tags_dropped.extend(f"{srec.pkg}:{t}" for t in bad)
            merged[key] = PkgRecord(
                pkg=srec.pkg,
                desc=srec.desc,
                repo_id=srec.repo_id,
                tags=clean_tags,
                repo_url=srec.repo_url,
                long_desc=srec.long_desc,
            )
            added_count += 1
            continue

        drec = dst_records[key]
        new_tags, bad, newly_added_tags = clean_and_union_tags(drec.tags, srec.tags, valid_tags)
        if bad:
            invalid_tags_dropped.extend(f"{drec.pkg}:{t}" for t in bad)

        new_repo_url = drec.repo_url or srec.repo_url
        new_long_desc = drec.long_desc or srec.long_desc
        meta_changed = (new_repo_url != drec.repo_url) or (new_long_desc != drec.long_desc)
        tags_changed = new_tags != drec.tags
        desc_diff = drec.desc != srec.desc

        if not desc_diff and not tags_changed and not meta_changed:
            skipped_identical += 1
            continue

        new_desc = drec.desc
        if desc_diff:
            if not drec.desc and srec.desc:
                new_desc = srec.desc
                meta_changed = True
            elif drec.desc and srec.desc:
                desc_conflicts.append((key, drec, srec))

        if tags_changed:
            tags_merged_count += 1
        if meta_changed:
            filled_meta_count += 1

        merged[key] = PkgRecord(
            pkg=drec.pkg,
            desc=new_desc,
            repo_id=drec.repo_id,
            tags=new_tags,
            repo_url=new_repo_url,
            long_desc=new_long_desc,
        )

    kept_profiles_desc = 0
    took_builder_desc = 0
    ai_errors = 0
    desc_decisions: list[str] = []

    if desc_conflicts:
        print(f"\nPhát hiện {len(desc_conflicts)} gói trùng (pkg, repo_id) nhưng khác desc:")
        if args.no_ai:
            kept_profiles_desc = len(desc_conflicts)
            print("  [--no-ai] Giữ toàn bộ desc của pnix-profiles.")
        else:
            load_env_file(args.env)
            base_url = os.environ.get("LMSTUDIO_URL", "").rstrip("/")
            model = os.environ.get("LMSTUDIO_MODEL", "")
            api_key = os.environ.get("LMSTUDIO_API_KEY", "")
            reasoning_effort = os.environ.get("LMSTUDIO_REASONING_EFFORT", "").strip()
            timeout = float(os.environ.get("LMSTUDIO_TIMEOUT", "180"))
            concurrency = max(1, args.concurrency or int(os.environ.get("LMSTUDIO_CONCURRENCY", "3")))

            if not base_url or not model:
                print("[Lỗi] Thiếu LMSTUDIO_URL hoặc LMSTUDIO_MODEL trong provider.env!", file=sys.stderr)
                return 1

            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            limits = httpx.Limits(max_connections=concurrency + 2, max_keepalive_connections=concurrency + 2)

            with httpx.Client(headers=headers, limits=limits) as client:
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    fut_map = {
                        pool.submit(
                            ask_ai_pick_desc,
                            client,
                            base_url,
                            model,
                            timeout,
                            reasoning_effort,
                            drec,
                            srec,
                        ): (key, drec, srec)
                        for key, drec, srec in desc_conflicts
                    }
                    for fut in as_completed(fut_map):
                        key, drec, srec = fut_map[fut]
                        try:
                            choice, reason = fut.result()
                        except Exception as exc:
                            ai_errors += 1
                            choice, reason = "profiles", f"AI error fallback: {exc}"
                        if choice == "builder":
                            merged[key].desc = srec.desc
                            took_builder_desc += 1
                        else:
                            kept_profiles_desc += 1
                        desc_decisions.append(
                            f"  - {key[0]}@{key[1]} -> [{choice}] ({reason})\n"
                            f"      profiles: {drec.desc}\n"
                            f"      builder : {srec.desc}"
                        )

            for line in sorted(desc_decisions):
                print(line)

    print("\n================ BÁO CÁO MERGE TSV ================")
    print(f"  Thêm mới             : {added_count:,}")
    print(f"  Bỏ qua (trùng hệt)   : {skipped_identical:,}")
    print(f"  Gộp union tags       : {tags_merged_count:,}")
    print(f"  Bù repo_url/long_desc: {filled_meta_count:,}")
    print(f"  Xung đột desc        : {len(desc_conflicts):,} (giữ profiles={kept_profiles_desc}, chọn builder={took_builder_desc}, lỗi AI={ai_errors})")
    print(f"  Tổng dòng sau merge  : {len(merged):,}")
    if invalid_tags_dropped:
        print(f"  Tag ngoài taxonomy   : {len(invalid_tags_dropped)} -> {', '.join(invalid_tags_dropped[:10])}")
    print("===================================================")

    if args.dry_run:
        print("[dry-run] Không ghi file đích.")
        return 0

    write_tsv_atomic(dst_path, merged)
    print(f"Đã ghi kết quả merge vào {dst_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
