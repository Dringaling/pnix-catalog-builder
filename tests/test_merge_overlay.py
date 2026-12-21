"""Unit tests for M204 overlay store migration, 6-column export, and merge_overlay."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(SRC / "overlay_desc"))

import merge_overlay  # noqa: E402
import store  # noqa: E402


class TestOverlayStoreAndMerge(unittest.TestCase):
    def test_legacy_db_migrates_without_data_loss(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "06_overlay_desc.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE items (
                    repo_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    catalog TEXT NOT NULL DEFAULT '',
                    src_desc TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    desc_hash TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    desc TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (repo_id, name)
                )
                """
            )
            conn.execute(
                "INSERT INTO items (repo_id, name, status, desc, note) VALUES ('void', 'htop', 'done', 'Xem tiến trình', 'Terminal')"
            )
            conn.commit()
            conn.close()

            conn2 = store.connect(db_path)
            row = conn2.execute("SELECT desc_overlay, note_overlay FROM items WHERE name='htop'").fetchone()
            self.assertEqual(row["desc_overlay"], "Xem tiến trình")
            self.assertEqual(row["note_overlay"], "Terminal")

            out_tsv = Path(td) / "void-overlay.tsv"
            n = store.export_tsv(conn2, [], out_tsv, distro="void")
            self.assertEqual(n, 1)
            lines = out_tsv.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], "scope\trepo_id\tname\tdesc_overlay\tnote_overlay\tnote")
            self.assertEqual(lines[1], "void\tvoid\thtop\tXem tiến trình\tTerminal\t")
            conn2.close()

    def test_merge_two_targets_and_conflict_resolver(self) -> None:
        src = [
            {
                "scope": "void",
                "repo_id": "void",
                "name": "htop",
                "desc_overlay": "Trình xem tiến trình TUI",
                "note_overlay": "Chỉ chạy terminal",
                "note": "Terminal only",
            },
            {
                "scope": "community",
                "repo_id": "osowoso",
                "name": "obsidian",
                "desc_overlay": "Ghi chú cá nhân",
                "note_overlay": "",
                "note": "Proprietary app",
            },
        ]
        overlay = [
            {
                "scope": "void",
                "repo_id": "void",
                "name": "htop",
                "desc_overlay": "Xem tiến trình cũ",
                "note_overlay": "",
            }
        ]
        official = [
            {"name": "htop", "repo_id": "void", "desc": "Process viewer", "note": "", "tags": "monitor", "repo_url": "", "long_desc": ""}
        ]
        community = [
            {"name": "obsidian", "repo_id": "osowoso", "desc": "Notes", "note": "Keep me", "tags": "note", "repo_url": "https://x", "long_desc": ""}
        ]
        stats = merge_overlay.merge_overlay_and_notes(
            src_rows=src,
            overlay_rows=overlay,
            official_rows=official,
            community_rows=community,
            overwrite_overlay=False,
            overwrite_note=False,
            resolver=lambda ctx, cur, inc: inc,
        )
        self.assertEqual(stats["overlay_added"], 1)
        self.assertEqual(stats["overlay_conflict_ai"], 1)
        self.assertEqual(overlay[0]["desc_overlay"], "Trình xem tiến trình TUI")
        self.assertEqual(overlay[0]["note_overlay"], "Chỉ chạy terminal")
        self.assertEqual(official[0]["note"], "Terminal only")
        self.assertEqual(community[0]["note"], "Keep me")


if __name__ == "__main__":
    unittest.main()
