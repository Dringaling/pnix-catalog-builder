"""Unit tests for shared src/llm_pipeline helpers."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

from llm_pipeline.phase_runner import map_results_by_key  # noqa: E402
from llm_pipeline.prompt_cfg import (  # noqa: E402
    DEFAULT_LANG_CODE,
    DEFAULT_LANG_NAME,
    load_prompt_config,
    validate_prompt_taxonomy,
)
from llm_pipeline.searx_prefetch import SearxCache, clean_snippets, normalize_query  # noqa: E402


class TestSearxCache(unittest.TestCase):
    def test_composite_key_and_max_3_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "searx_cache.jsonl"
            cache = SearxCache(path, max_per_name=3)
            cache.put("bat", "bat query one", "s1", fetched_at="2026-01-01T00:00:01+00:00")
            cache.put("bat", "bat query two", "s2", fetched_at="2026-01-01T00:00:02+00:00")
            cache.put("bat", "bat query three", "s3", fetched_at="2026-01-01T00:00:03+00:00")
            cache.put("bat", "bat query four", "s4", fetched_at="2026-01-01T00:00:04+00:00")
            self.assertEqual(len(cache), 3)
            self.assertIsNone(cache.get("bat", "bat query one"))
            self.assertEqual(cache.get("bat", "bat query four"), "s4")
            cache.flush()

            reloaded = SearxCache(path, max_per_name=3)
            self.assertEqual(len(reloaded), 3)
            newest = reloaded.list_for_name("bat")[0]
            self.assertEqual(newest["query"], "bat query four")

    def test_normalize_query_and_clean_snippets(self) -> None:
        self.assertIsNone(normalize_query("too short"))
        self.assertEqual(normalize_query("Bat Cat Clone Linux CLI"), "bat cat clone linux cli")
        raw = "### Noise\nThe site owner hides the web page description.\n\n### Arch Wiki\nbat is a cat clone for linux."
        cleaned = clean_snippets(raw, "bat", searx_lang="en")
        self.assertIn("bat is a cat clone", cleaned)
        self.assertNotIn("hides the web page", cleaned)


class TestPromptCfg(unittest.TestCase):
    def test_defaults_and_taxonomy_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tax = Path(td) / "taxonomy.toml"
            tax.write_text('[tags]\ncli = "CLI"\ndev = "Dev"\n', encoding="utf-8")
            cfg_path = Path(td) / "prompt.toml"
            cfg_path.write_text(
                '[[examples]]\nname = "foo"\ntags = "cli,dev"\nout_tags = ["cli"]\n',
                encoding="utf-8",
            )
            cfg = load_prompt_config(cfg_path, taxonomy_path=tax)
            self.assertEqual(cfg["lang_code"], DEFAULT_LANG_CODE)
            self.assertEqual(cfg["lang_name"], DEFAULT_LANG_NAME)
            self.assertTrue(cfg["forbidden_chars_regex"])

    def test_taxonomy_guard_fails_on_unknown_tag(self) -> None:
        bad_cfg = {"examples": [{"name": "foo", "tags": "cli,bogus_tag"}]}
        with self.assertRaises(ValueError):
            validate_prompt_taxonomy(bad_cfg, {"cli", "dev"}, source="bad.toml")

    def test_real_ai_tag_default_toml_matches_taxonomy(self) -> None:
        root = Path(__file__).resolve().parent.parent
        cfg = load_prompt_config(
            root / "config" / "ai_tag" / "default.toml",
            taxonomy_path=root / "config" / "taxonomy.toml",
        )
        self.assertGreaterEqual(len(cfg["examples"]), 3)


class TestPhaseRunner(unittest.TestCase):
    def test_map_results_by_name_repo_id(self) -> None:
        items = [
            {"name": "obsidian", "repo_id": "void"},
            {"name": "obsidian", "repo_id": "osowoso"},
        ]
        raw = [
            {"name": "obsidian", "repo_id": "osowoso", "tags": ["note"]},
            {"name": "obsidian", "repo_id": "void", "tags": ["knowledge"]},
        ]
        mapped = map_results_by_key(items, raw)
        self.assertEqual(mapped[("obsidian", "void")]["tags"], ["knowledge"])
        self.assertEqual(mapped[("obsidian", "osowoso")]["tags"], ["note"])


if __name__ == "__main__":
    unittest.main()


class TestLMStudioConfigAndTargets(unittest.TestCase):
    def test_load_lmstudio_config_precedence(self) -> None:
        import os
        from llm_client import load_lmstudio_config

        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / "provider.env"
            env.write_text(
                "LMSTUDIO_URL=http://env-host:1234\n"
                "LMSTUDIO_MODEL=env-model\n"
                "LMSTUDIO_BATCH_SIZE=12\n"
                "LMSTUDIO_CONCURRENCY=4\n",
                encoding="utf-8",
            )
            old = {k: os.environ.pop(k, None) for k in ("LMSTUDIO_URL", "LMSTUDIO_MODEL", "LMSTUDIO_BATCH_SIZE", "LMSTUDIO_CONCURRENCY")}
            try:
                cfg = load_lmstudio_config(env)
                self.assertEqual(cfg.batch_size, 12)
                self.assertEqual(cfg.concurrency, 4)
                cfg2 = load_lmstudio_config(env, batch_size=6, concurrency=1)
                self.assertEqual(cfg2.batch_size, 6)
                self.assertEqual(cfg2.concurrency, 1)
            finally:
                for k, v in old.items():
                    if v is not None:
                        os.environ[k] = v

    def test_parse_targets(self) -> None:
        from llm_pipeline.merge_resolver import parse_targets

        self.assertEqual(parse_targets("", ("desc_overlay", "note_overlay", "note"), ("desc_overlay",)), ["desc_overlay"])
        self.assertEqual(parse_targets("all", ("desc_overlay", "note_overlay", "note"), ("desc_overlay",)), ["desc_overlay", "note_overlay", "note"])
        with self.assertRaises(ValueError):
            parse_targets("bogus", ("desc_overlay",), ("desc_overlay",))
