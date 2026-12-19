#!/usr/bin/env python3
"""Placeholder Bước 01 cho Debian / Ubuntu / Linux Mint / MX Linux (đọc Packages.gz -> 01_raw.db)."""

from __future__ import annotations

import sys


def main() -> int:
    print(
        "[TODO] src/ingest/debian_apt.py chưa triển khai.\n"
        "Kế hoạch: Parse RFC822 từ Packages.gz (Package, Description, Homepage, Section, Depends)\n"
        "-> xuất build/<distro>/<catalog>/01_raw.db theo schema chung PRIMARY KEY (pkg, repo_id) "
        "(kèm repo_id, repo_url, long_desc).",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
