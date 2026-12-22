.PHONY: init extract 01 ingest-tsv classify 02 auto-tag 03 ai-tag 04 export 05 \
	merge merge-dry merge-excluded merge-no-ai \
	overlay-desc overlay-desc-include overlay-desc-export \
	merge-overlay merge-overlay-dry merge-overlay-excluded merge-overlay-overwrite merge-overlay-overwrite-all merge-overlay-no-ai \
	reset-desc-decision reset-overlay-decision reset-overlay \
	all audit clean-db

DISTRO ?= void
CATALOG ?= void-official
LANG_CODE ?= vi
TARGETS ?= desc_overlay

# Sync uv environment
init:
	uv sync

# Step 01 (source template): Extract void-packages/srcpkgs -> build/<distro>/<catalog>/01_raw.db
extract:
	uv run python src/01_extract.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
01: extract

# Step 01 (7-col TSV): Ingest input/<distro>/<catalog>.tsv -> build/<distro>/<catalog>/03_auto_tagged.db
ingest-tsv:
	uv run python src/01_ingest_tsv.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)

# Step 02: Classify drop / auto / ai -> build/<distro>/<catalog>/02_classified.db
classify:
	uv run python src/02_classify.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
02: classify

# Step 03: Auto-tag from config/<distro>/rules.toml -> build/<distro>/<catalog>/03_auto_tagged.db
auto-tag:
	uv run python src/03_auto_tag.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
03: auto-tag

# Step 04: AI tag via LM Studio + SearXNG prefetch -> build/<distro>/<catalog>/04_ai_tagged.db
ai-tag:
	uv run python src/04_ai_tag.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
04: ai-tag

# Step 05: Export 7-column TSV -> dist/<distro>/<catalog>.tsv
export:
	uv run python src/05_export.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
05: export

# Merge dist/<distro>/<catalog>.tsv into ../pnix-profiles/catalog/<distro>/<catalog>.tsv
merge:
	uv run python src/merge_to_profiles.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)

merge-dry:
	uv run python src/merge_to_profiles.py --distro $(DISTRO) --catalog $(CATALOG) --dry-run $(ARGS)

merge-excluded:
	uv run python src/merge_to_profiles.py --distro $(DISTRO) --catalog $(CATALOG) --excluded-existed $(ARGS)

merge-no-ai:
	uv run python src/merge_to_profiles.py --distro $(DISTRO) --catalog $(CATALOG) --no-ai $(ARGS)

# Step 06 (standalone): Generate localized overlay + EN note -> dist/<distro>/<lang>/<distro>-overlay.tsv (7 cols)
overlay-desc:
	uv run python src/overlay_desc/06_overlay_desc.py --distro $(DISTRO) --lang $(LANG_CODE) $(ARGS)

overlay-desc-include:
	uv run python src/overlay_desc/06_overlay_desc.py --distro $(DISTRO) --lang $(LANG_CODE) --include-existing $(ARGS)

overlay-desc-export:
	uv run python src/overlay_desc/06_overlay_desc.py --distro $(DISTRO) --lang $(LANG_CODE) --export-only $(ARGS)

# Merge dist/<distro>/<lang>/<distro>-overlay.tsv into pnix-profiles (2 targets)
merge-overlay:
	uv run python src/merge_overlay.py --distro $(DISTRO) --lang $(LANG_CODE) --targets $(TARGETS) $(ARGS)

merge-overlay-dry:
	uv run python src/merge_overlay.py --distro $(DISTRO) --lang $(LANG_CODE) --targets $(TARGETS) --dry-run $(ARGS)

merge-overlay-excluded:
	uv run python src/merge_overlay.py --distro $(DISTRO) --lang $(LANG_CODE) --excluded-existed $(ARGS)

merge-overlay-overwrite:
	uv run python src/merge_overlay.py --distro $(DISTRO) --lang $(LANG_CODE) --overwrite-overlay $(ARGS)

merge-overlay-overwrite-all:
	uv run python src/merge_overlay.py --distro $(DISTRO) --lang $(LANG_CODE) --overwrite-overlay --overwrite-note $(ARGS)

merge-overlay-no-ai:
	uv run python src/merge_overlay.py --distro $(DISTRO) --lang $(LANG_CODE) --no-ai $(ARGS)

# Reset cached AI decisions or generated overlay fields (keeps DB files & searx_cache.jsonl intact)
reset-desc-decision:
	uv run python src/reset_state.py desc-decision --distro $(DISTRO) --catalog $(CATALOG)

reset-overlay-decision:
	uv run python src/reset_state.py overlay-decision --distro $(DISTRO) --lang $(LANG_CODE)

reset-overlay:
	uv run python src/reset_state.py overlay --distro $(DISTRO) --lang $(LANG_CODE)

# Run full pipeline sequentially
all:
	uv run python src/run_all.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)

# Re-run classify and print summary stats for tuning config/<distro>/rules.toml
audit: classify
	@sqlite3 -header -column build/$(DISTRO)/$(CATALOG)/02_classified.db \
		"SELECT route, COUNT(*) AS total FROM packages GROUP BY route;"
	@echo "--- DROP reasons ---"
	@sqlite3 -header -column build/$(DISTRO)/$(CATALOG)/02_classified.db \
		"SELECT drop_reason, COUNT(*) AS total FROM packages WHERE route='drop' GROUP BY drop_reason ORDER BY total DESC;"

# Delete local SQLite DBs for current catalog (preserves cache/)
clean-db:
	rm -f build/$(DISTRO)/$(CATALOG)/*.db build/$(DISTRO)/$(CATALOG)/*.db-*
