.PHONY: init extract 01 classify 02 auto-tag 03 ai-tag 04 export 05 all audit clean-db

# Đồng bộ môi trường uv
init:
	uv sync

# Bước 01: Trích xuất void-packages/srcpkgs -> build/01_raw.db
extract:
	uv run python src/01_extract.py
01: extract

# Bước 02: Phân luồng drop / auto / ai -> build/02_classified.db
classify:
	uv run python src/02_classify.py
02: classify

# Bước 03: Tự sinh tags từ rules.toml -> build/03_auto_tagged.db
auto-tag:
	uv run python src/03_auto_tag.py
03: auto-tag

# Bước 04: Gắn tags bằng LM Studio + SearXNG -> build/04_ai_tagged.db
ai-tag:
	uv run python src/04_ai_tag.py $(ARGS)
04: ai-tag

# Bước 05: Xuất thành phẩm -> dist/void-official.tsv
export:
	uv run python src/05_export.py $(ARGS)
05: export

# Chạy tuần tự cả 5 bước
all:
	uv run python src/run_all.py $(ARGS)

# Chạy lại classify và in bảng thống kê để tinh chỉnh rules.toml
audit: classify
	@sqlite3 -header -column build/02_classified.db \
		"SELECT route, COUNT(*) AS total FROM packages GROUP BY route;"
	@echo "--- Chi tiết lý do DROP ---"
	@sqlite3 -header -column build/02_classified.db \
		"SELECT drop_reason, COUNT(*) AS total FROM packages WHERE route='drop' GROUP BY drop_reason ORDER BY total DESC;"

# Xóa sạch DB local trong build/ (không đụng vào cache/*.jsonl)
clean-db:
	rm -f build/*.db build/*.db-*
