#!/usr/bin/env python3
"""Chạy tuần tự các bước của pnix-catalog-builder theo --distro và --catalog."""

from __future__ import annotations

import argparse
from pathlib import Path
import shlex
import subprocess
import sys
import time

from common import DEFAULT_CATALOG, DEFAULT_DISTRO, resolve_catalog_paths

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = Path(__file__).resolve().parent

STEP_TITLES: dict[int, str] = {
    1: "Bước 01: Trích xuất metadata nguồn",
    2: "Bước 02: Lọc bỏ gói thư viện / phụ thuộc ngầm",
    3: "Bước 03: Gắn tag tự động bằng luật cứng (auto-tag)",
    4: "Bước 04: Gắn tag & rà soát bằng AI + SearXNG",
    5: "Bước 05: Kiểm chứng taxonomy & xuất dist/<distro>/<catalog>.tsv",
}


def resolve_step_script(step: int, use_tsv: bool = False) -> Path:
    if step == 1:
        return SRC_DIR / ("01_ingest_tsv.py" if use_tsv else "01_extract.py")
    prefix = f"{step:02d}_"
    matches = sorted(SRC_DIR.glob(f"{prefix}*.py"))
    if not matches:
        raise FileNotFoundError(f"Không tìm thấy script cho bước {step:02d} ({SRC_DIR / (prefix + '*.py')})")
    if len(matches) > 1:
        names = ", ".join(m.name for m in matches)
        raise RuntimeError(f"Có nhiều script khớp bước {step:02d}: {names}")
    return matches[0]


def format_duration(seconds: float) -> str:
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{seconds:.1f}s"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Chạy tuần tự các bước build catalog đa distro cho pnix."
    )
    parser.add_argument("--distro", default=DEFAULT_DISTRO, help=f"Tên distro (mặc định: {DEFAULT_DISTRO})")
    parser.add_argument("--catalog", default=DEFAULT_CATALOG, help=f"Tên catalog (mặc định: {DEFAULT_CATALOG})")
    parser.add_argument("--from", dest="start_step", type=int, choices=range(1, 6), default=1, help="Bắt đầu từ bước (1-5)")
    parser.add_argument("--to", dest="end_step", type=int, choices=range(1, 6), default=5, help="Dừng ở bước (1-5)")
    parser.add_argument("--skip-ai", action="store_true", help="Bỏ qua Bước 04 (04_ai_tag.py)")
    parser.add_argument(
        "--scope",
        choices=("ai", "auto", "all"),
        default="all",
        help="Phạm vi truyền cho Bước 04 (mặc định: all)",
    )
    parser.add_argument("--rebuild", action="store_true", help="Truyền --rebuild vào Bước 04")
    parser.add_argument("--no-drop", action="store_true", help="Truyền --no-drop vào Bước 04")
    parser.add_argument("--strict", action="store_true", help="Truyền --strict vào Bước 05")
    parser.add_argument("--ai-args", default="", help="Tham số bổ sung truyền thẳng vào Bước 04")
    parser.add_argument("--export-args", default="", help="Tham số bổ sung truyền thẳng vào Bước 05")
    parser.add_argument("--dry-run", action="store_true", help="Chỉ in lệnh sẽ chạy, không thực thi")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.start_step > args.end_step:
        print(f"[Lỗi] --from ({args.start_step}) không thể lớn hơn --to ({args.end_step}).", file=sys.stderr)
        return 1

    paths = resolve_catalog_paths(args.distro, args.catalog)
    use_tsv = paths.input_tsv.exists()

    # Nếu đầu vào là TSV (vd void-community.tsv), 01_ingest_tsv.py xuất thẳng 03_auto_tagged.db
    raw_steps = range(args.start_step, args.end_step + 1)
    steps = [
        s
        for s in raw_steps
        if not (args.skip_ai and s == 4) and not (use_tsv and s in (2, 3))
    ]
    plan: list[tuple[int, list[str]]] = []

    try:
        for step in steps:
            script = resolve_step_script(step, use_tsv=use_tsv)
            cmd = [sys.executable, str(script), "--distro", args.distro, "--catalog", args.catalog]
            if step == 4:
                cmd.extend(["--scope", "ai" if use_tsv else args.scope])
                if args.rebuild:
                    cmd.append("--rebuild")
                if args.no_drop:
                    cmd.append("--no-drop")
                if args.ai_args.strip():
                    cmd.extend(shlex.split(args.ai_args))
            elif step == 5:
                if args.strict:
                    cmd.append("--strict")
                if args.export_args.strip():
                    cmd.extend(shlex.split(args.export_args))
            plan.append((step, cmd))
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"[Lỗi] {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        for step, cmd in plan:
            print(f"[Bước {step:02d}] {shlex.join(cmd)}")
        return 0

    t_all = time.perf_counter()
    timings: list[tuple[int, float]] = []

    try:
        for step, cmd in plan:
            print(f"\n==================== {STEP_TITLES[step]} ====================")
            print(f"$ {shlex.join(cmd)}", flush=True)
            t0 = time.perf_counter()
            res = subprocess.run(cmd, cwd=ROOT)
            elapsed = time.perf_counter() - t0

            if res.returncode != 0:
                print(
                    f"\n[Dừng pipeline] Bước {step:02d} thất bại với mã lỗi {res.returncode} "
                    f"sau {format_duration(elapsed)}.",
                    file=sys.stderr,
                )
                return res.returncode

            timings.append((step, elapsed))
            print(f"-> Hoàn tất bước {step:02d} trong {format_duration(elapsed)}")
    except KeyboardInterrupt:
        print("\n[Đã hủy] Người dùng bấm Ctrl+C.", file=sys.stderr)
        return 130

    total_elapsed = time.perf_counter() - t_all
    print("\n==================== TỔNG KẾT PIPELINE ====================")
    for step, elapsed in timings:
        print(f"  Bước {step:02d}: {format_duration(elapsed)}")
    print(f"  Tổng   : {format_duration(total_elapsed)}")
    print("===========================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
