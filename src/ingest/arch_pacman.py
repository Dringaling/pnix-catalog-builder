#!/usr/bin/env python3
"""Placeholder Bước 01 cho Arch Linux / CachyOS / EndeavourOS (đọc core.db/extra.db -> 01_raw.db)."""

from __future__ import annotations

import sys


def main() -> int:
    print(
        "[TODO] src/ingest/arch_pacman.py chưa triển khai.\n"
        "Kế hoạch: Giải nén *.db (.tar.gz), parse %NAME%, %DESC%, %URL%, %DEPENDS%, %GROUPS%\n"
        "-> xuất build/<distro>/<catalog>/01_raw.db theo schema chung PRIMARY KEY (pkg, repo_id).",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
