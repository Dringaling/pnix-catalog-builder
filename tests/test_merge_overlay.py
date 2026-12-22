"""Unit tests for M204/post-M207 overlay store migration, 7-column export, and batched merge_overlay."""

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
from llm_pipeline.prompt_cfg import load_prompt_config  # noqa: E402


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
            row = conn2.execute("SELECT desc_overlay, note_overlay, decision FROM items WHERE name='htop'").fetchone()
            self.assertEqual(row["desc_overlay"], "Xem tiến trình")
            self.assertEqual(row["note_overlay"], "Terminal")
            self.assertEqual(row["decision"], "")

            out_tsv = Path(td) / "void-overlay.tsv"
            n = store.export_tsv(conn2, [], out_tsv, distro="void")
            self.assertEqual(n, 1)
            lines = out_tsv.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], "scope\trepo_id\tname\tdesc_overlay\tnote_overlay\tnote\tdecision")
            self.assertEqual(lines[1], "void\tvoid\thtop\tXem tiến trình\tTerminal\t\t")
            conn2.close()

    def test_merge_prompt_toml_matches_taxonomy(self) -> None:
        root = Path(__file__).resolve().parent.parent
        cfg = load_prompt_config(
            root / "config" / "merge_overlay" / "default.toml",
            taxonomy_path=root / "config" / "taxonomy.toml",
        )
        self.assertGreaterEqual(len(cfg["examples"]), 3)

    def test_phase1_merge_excluded_existed_and_resume_decision(self) -> None:
        src = [
            {
                "scope": "void",
                "repo_id": "void",
                "name": "htop",
                "desc_overlay": "Trình xem tiến trình TUI",
                "note_overlay": "Chỉ chạy terminal",
                "note": "Terminal only",
                "decision": "",
            },
            {
                "scope": "void",
                "repo_id": "void",
                "name": "ffmpeg",
                "desc_overlay": "Bộ CLI media",
                "note_overlay": "",
                "note": "",
                "decision": "candidate",
            },
        ]
        overlay = [
            {"scope": "void", "repo_id": "void", "name": "htop", "desc_overlay": "Cũ", "note_overlay": ""},
            {"scope": "void", "repo_id": "void", "name": "ffmpeg", "desc_overlay": "Rất cũ", "note_overlay": ""},
        ]
        official = [
            {"name": "htop", "repo_id": "void", "desc": "Interactive process viewer", "note": "", "tags": "monitor,sys,tui,cli", "repo_url": "", "long_desc": ""},
            {"name": "ffmpeg", "repo_id": "void", "desc": "Media suite", "note": "", "tags": "video,cli", "repo_url": "", "long_desc": ""},
        ]
        stats, conflicts = merge_overlay.phase1_merge(
            src_rows=src,
            overlay_rows=overlay,
            official_rows=official,
            community_rows=[],
            excluded_existed=False,
        )
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["name"], "htop")
        self.assertEqual(stats["overlay_reused_decision"], 1)
        self.assertEqual(overlay[1]["desc_overlay"], "Bộ CLI media")
        self.assertEqual(overlay[0]["note_overlay"], "Chỉ chạy terminal")
        self.assertEqual(official[0]["note"], "Terminal only")

        # With --excluded-existed, existing desc_overlay is skipped, empty note_overlay & note still filled.
        overlay2 = [{"scope": "void", "repo_id": "void", "name": "htop", "desc_overlay": "Giữ nguyên", "note_overlay": ""}]
        official2 = [{"name": "htop", "repo_id": "void", "desc": "Process viewer", "note": "", "tags": "monitor", "repo_url": "", "long_desc": ""}]
        stats2, conflicts2 = merge_overlay.phase1_merge(
            src_rows=[src[0]],
            overlay_rows=overlay2,
            official_rows=official2,
            community_rows=[],
            excluded_existed=True,
        )
        self.assertEqual(len(conflicts2), 0)
        self.assertEqual(overlay2[0]["desc_overlay"], "Giữ nguyên")
        self.assertEqual(overlay2[0]["note_overlay"], "Chỉ chạy terminal")
        self.assertEqual(official2[0]["note"], "Terminal only")


if __name__ == "__main__":
    unittest.main()
