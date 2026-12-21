.PHONY: overlay-desc init extract 01 ingest-tsv classify 02 auto-tag 03 ai-tag 04 export 05 merge all audit clean-db

DISTRO ?= void
CATALOG ?= void-official
LANG_CODE ?= vi

# Đồng bộ môi trường uv
init:
	uv sync

# Bước 01 (source template): Trích xuất void-packages/srcpkgs -> build/<distro>/<catalog>/01_raw.db
extract:
	uv run python src/01_extract.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
01: extract

# Bước 01 (TSV 6 cột): Nạp input/<distro>/<catalog>.tsv -> build/<distro>/<catalog>/03_auto_tagged.db
ingest-tsv:
	uv run python src/01_ingest_tsv.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)

# Bước 02: Phân luồng drop / auto / ai -> build/<distro>/<catalog>/02_classified.db
classify:
	uv run python src/02_classify.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
02: classify

# Bước 03: Tự sinh tags từ config/<distro>/rules.toml -> build/<distro>/<catalog>/03_auto_tagged.db
auto-tag:
	uv run python src/03_auto_tag.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
03: auto-tag

# Bước 04: Gắn tags bằng LM Studio + SearXNG -> build/<distro>/<catalog>/04_ai_tagged.db
ai-tag:
	uv run python src/04_ai_tag.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
04: ai-tag

# Bước 05: Xuất thành phẩm -> dist/<distro>/<catalog>.tsv
export:
	uv run python src/05_export.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)
05: export

# Merge dist/<distro>/<catalog>.tsv vào ../pnix-profiles/catalog/<distro>/<catalog>.tsv
merge:
	uv run python src/merge_to_profiles.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)

# Bước 06 (độc lập): Sinh overlay desc+note đa ngôn ngữ -> dist/<distro>/<lang>/<distro>-desc-override.tsv
overlay-desc:
	uv run python src/overlay_desc/06_overlay_desc.py --distro $(DISTRO) --lang $(LANG_CODE) $(ARGS)

# Chạy tuần tự toàn bộ pipeline
all:
	uv run python src/run_all.py --distro $(DISTRO) --catalog $(CATALOG) $(ARGS)

# Chạy lại classify và in bảng thống kê để tinh chỉnh config/<distro>/rules.toml
audit: classify
	@sqlite3 -header -column build/$(DISTRO)/$(CATALOG)/02_classified.db \
		"SELECT route, COUNT(*) AS total FROM packages GROUP BY route;"
	@echo "--- Chi tiết lý do DROP ---"
	@sqlite3 -header -column build/$(DISTRO)/$(CATALOG)/02_classified.db \
		"SELECT drop_reason, COUNT(*) AS total FROM packages WHERE route='drop' GROUP BY drop_reason ORDER BY total DESC;"

# Xóa sạch DB local của catalog hiện tại (không đụng vào cache/)
clean-db:
	rm -f build/$(DISTRO)/$(CATALOG)/*.db build/$(DISTRO)/$(CATALOG)/*.db-*
