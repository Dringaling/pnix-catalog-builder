import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "overlay_desc"))

import common  # noqa: E402
import fewshot  # noqa: E402
import prompt  # noqa: E402
import searx  # noqa: E402
import store  # noqa: E402
import validate  # noqa: E402

CFG = tomllib.loads((ROOT / "config" / "overlay_desc" / "vi.toml").read_text(encoding="utf-8"))


class ValidateTests(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(validate.validate_entry({"desc": "Trình phát media nhẹ", "note": ""}, CFG),
                         ("Trình phát media nhẹ", ""))

    def test_tab_newline(self):
        for bad in ("a\tb", "a\nb"):
            with self.assertRaises(ValueError):
                validate.validate_entry({"desc": bad, "note": ""}, CFG)

    def test_empty_and_long(self):
        with self.assertRaises(ValueError):
            validate.validate_entry({"desc": " ", "note": ""}, CFG)
        with self.assertRaises(ValueError):
            validate.validate_entry({"desc": "ạ" * 400, "note": ""}, CFG)

    def test_no_diacritics(self):
        with self.assertRaises(ValueError):
            validate.validate_entry({"desc": "A very nice program for editing images", "note": ""}, CFG)
        validate.validate_entry({"desc": "Shell Zsh", "note": ""}, CFG)


class FewshotTests(unittest.TestCase):
    def test_select_by_tag(self):
        pool = [
            {"pkg": "f", "desc": "", "tags": "", "out_desc": "", "out_note": "", "fixed": True},
            {"pkg": "a", "desc": "", "tags": "x", "out_desc": "", "out_note": "", "fixed": False},
            {"pkg": "b", "desc": "", "tags": "game", "out_desc": "", "out_note": "", "fixed": False},
        ]
        got = [p["pkg"] for p in fewshot.select_shots(pool, {"game"}, 2)]
        self.assertEqual(got, ["f", "b"])

    def test_read_override_3_and_4_cols(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "o.tsv"
            p.write_text("scope\tname\tdesc\nvoid\tmpv\tTrình phát\nvoid\tvlc\tVLC\tghi chú\n", encoding="utf-8")
            rows = fewshot.read_override(p)
            self.assertEqual(rows[0]["note"], "")
            self.assertEqual(rows[1]["note"], "ghi chú")


class PromptTests(unittest.TestCase):
    def test_lang_name_in_prompt(self):
        self.assertIn("Vietnamese", prompt.build_system_prompt(CFG, True))

    def test_unknown_lang(self):
        with self.assertRaises(SystemExit):
            prompt.load_lang_config(ROOT / "config" / "overlay_desc" / "zz.toml", "zz")


class StoreTests(unittest.TestCase):
    def test_hydrate_and_export(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            conn = store.connect(d / "x.db")
            rows = [{"pkg": "b", "desc": "B", "tags": "t"}, {"pkg": "a", "desc": "A", "tags": "t"}]
            store.sync_items(conn, "void", "void-official", rows, {("void", "a")})
            h = store.src_hash("b", "B", "t")
            cache = d / "c.jsonl"
            cache.write_text(
                json.dumps({"repo_id": "void", "name": "b", "desc_hash": h, "desc": "Bê", "note": "n", "model": "m"}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(store.hydrate_from_jsonl(conn, cache), 1)
            out = d / "o.tsv"
            n = store.export_tsv(conn, [{"scope": "void", "name": "a", "desc": "Á", "note": ""}], out)
            self.assertEqual(n, 2)
            lines = out.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], "scope\tname\tdesc\tnote")
            self.assertEqual(lines[1], "void\ta\tÁ\t")
            self.assertEqual(lines[2], "void\tb\tBê\tn")

    def test_stale_hash_not_restored(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            conn = store.connect(d / "x.db")
            store.sync_items(conn, "void", "c", [{"pkg": "b", "desc": "B", "tags": ""}], set())
            cache = d / "c.jsonl"
            cache.write_text(json.dumps({"repo_id": "void", "name": "b", "desc_hash": "old", "desc": "x"}) + "\n")
            self.assertEqual(store.hydrate_from_jsonl(conn, cache), 0)

    def test_same_name_two_repos(self):
        with tempfile.TemporaryDirectory() as d:
            conn = store.connect(Path(d) / "x.db")
            rows = [
                {"pkg": "brave", "desc": "B", "tags": "", "repo_id": "osowoso"},
                {"pkg": "brave", "desc": "B", "tags": "", "repo_id": "brgvos"},
            ]
            store.sync_items(conn, "void", "void-community", rows, set())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 2)

    def test_legacy_community_scope(self):
        keys = {("community", "obsidian")}
        self.assertTrue(store.is_overridden("void", "osowoso", "obsidian", keys))
        self.assertFalse(store.is_overridden("void", "void", "obsidian", keys))


class SearxTests(unittest.TestCase):
    def test_cache_file_distinct(self):
        self.assertNotEqual(common.OVERLAY_SEARX_CACHE_FILE, common.SEARX_CACHE_FILE)
        self.assertEqual(common.OVERLAY_SEARX_CACHE_FILE.parent, common.CACHE_DIR)

    def test_normalize(self):
        self.assertIsNone(searx.normalize_query("foo bar"))
        self.assertEqual(len(searx.normalize_query("a b c d e f g h i j").split()), 8)
        self.assertEqual(searx.normalize_query("Foo Bar Baz"), "foo bar baz")


class PathTests(unittest.TestCase):
    def test_dist_layout(self):
        p = common.resolve_overlay_paths("void", "vi")
        self.assertEqual(p.dist_file, common.DIST_DIR / "void" / "vi" / "void-desc-override.tsv")
        self.assertEqual(p.override_file.name, "void-desc-override.tsv")
        self.assertEqual(p.override_file.parent.name, "vi")


class SmokeTests(unittest.TestCase):
    def test_phase_ab_flow_mock(self):
        import importlib.util
        import threading
        from types import SimpleNamespace

        spec = importlib.util.spec_from_file_location("ov06", ROOT / "src" / "overlay_desc" / "06_overlay_desc.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        calls = []

        def fake_chat(client, base_url, model, sys_prompt, user_text, *a, **k):
            calls.append(user_text)
            if "search_context" in user_text:
                return {"results": [
                    {"pkg": "need", "desc": "Công cụ tra cứu mạng", "note": "Cần internet", "search_query": ""},
                ]}
            return {"results": [
                {"pkg": "htop", "desc": "Công cụ dòng lệnh xem tiến trình", "note": "Chạy trên terminal", "search_query": ""},
                {"pkg": "need", "desc": "Bản nháp tạm thời", "note": "", "search_query": "need linux cli tool"},
                {"pkg": "bad", "desc": "", "note": "", "search_query": ""},
            ]}

        mod.chat_json = fake_chat

        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            conn = store.connect(d / "x.db")
            mod.ensure_schema(conn)
            rows = [
                {"pkg": "htop", "desc": "x", "tags": "cli"},
                {"pkg": "need", "desc": "z", "tags": "cli"},
                {"pkg": "bad", "desc": "y", "tags": ""},
            ]
            store.sync_items(conn, "void", "void-official", rows, set())
            paths = SimpleNamespace(cache_file=d / "cache.jsonl")
            ctx = {
                "cfg": CFG,
                "pool": [],
                "shot_limit": 5,
                "client": None,
                "base_url": "",
                "model": "m",
                "timeout": 1,
                "reasoning": "",
                "search": True,
                "active_lock": threading.Lock(),
                "active_batches": 0,
                "log": lambda *a, **k: None,
            }
            pending = conn.execute("SELECT * FROM items WHERE status='pending' ORDER BY repo_id, name").fetchall()
            queued = mod.run_phase_a(ctx, conn, paths, pending, batch_size=10, concurrency=1, prefetcher=None)
            self.assertEqual(queued, {("void", "need")})

            status = dict(conn.execute("SELECT name, status FROM items").fetchall())
            self.assertEqual(status["htop"], "done")
            self.assertEqual(status["need"], "need_search")
            self.assertEqual(status["bad"], "failed")

            # Giả lập prefetch đã lấy được snippet cho 'need'
            with conn:
                conn.execute(
                    "UPDATE search_queue SET snippets_json=?, fetched=1 WHERE repo_id='void' AND name='need'",
                    (json.dumps("need is a CLI tool", ensure_ascii=False),),
                )
            mod.run_phase_b(ctx, conn, paths, queued, limit=0, batch_size_b=10, concurrency=1)
            row_need = conn.execute("SELECT status, desc FROM items WHERE repo_id='void' AND name='need'").fetchone()
            self.assertEqual(row_need["status"], "done")
            self.assertEqual(row_need["desc"], "Công cụ tra cứu mạng")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM search_queue").fetchone()[0], 0)
            self.assertTrue(any("search_context" in c for c in calls))

    def test_retry_failed_routes_with_snippets_to_phase_b(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("ov06_retry", ROOT / "src" / "overlay_desc" / "06_overlay_desc.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as d:
            conn = store.connect(Path(d) / "x.db")
            mod.ensure_schema(conn)
            rows = [
                {"pkg": "a", "desc": "A", "tags": ""},
                {"pkg": "b", "desc": "B", "tags": ""},
            ]
            store.sync_items(conn, "void", "void-official", rows, set())
            h_b = store.src_hash("b", "B", "")
            with conn:
                conn.execute("UPDATE items SET status='failed', attempts=3, last_error='err'")
                conn.execute(
                    """
                    INSERT INTO search_queue
                        (repo_id, name, desc_hash, search_query, snippets_json, fetched, attempts)
                    VALUES ('void', 'b', ?, 'b linux cli tool', '"snippet"', 1, 3)
                    """,
                    (h_b,),
                )
            n_a, n_b = mod.retry_failed_items(conn)
            self.assertEqual((n_a, n_b), (1, 1))
            status = dict(conn.execute("SELECT name, status FROM items").fetchall())
            self.assertEqual(status, {"a": "pending", "b": "need_search"})


if __name__ == "__main__":
    unittest.main()
