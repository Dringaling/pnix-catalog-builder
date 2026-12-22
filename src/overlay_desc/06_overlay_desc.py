#!/usr/bin/env python3
"""Bước 06: Sinh overlay desc + note đa ngôn ngữ (2 pha A/B + prefetch SearXNG nền).

- Pha A: Gọi LLM cho toàn bộ gói pending (allow_search=True nếu bật search), KHÔNG chờ SearXNG.
  Gói nào phát sinh search_query được đưa vào bảng search_queue (status='need_search') và
  đẩy ngay vào luồng nền SearxPrefetcher trong khi pha A vẫn chạy các batch tiếp theo.
- Pha B: Nạp sẵn search_context đã prefetch từ search_queue, gọi LLM (allow_search=False).

Đầu ra: dist/<distro>/<lang>/<distro>-desc-override.tsv (scope, name, desc, note).
Báo cáo lỗi (nếu có): <db_stem>-errors.tsv cạnh file SQLite.
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import json
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import httpx  # noqa: E402

from common import (  # noqa: E402
    DEFAULT_DISTRO,
    DEFAULT_LANG,
    INPUT_DIR,
    ROOT_DIR,
    resolve_overlay_paths,
)
from llm_client import build_headers, chat_json, ensure_model_loaded, load_env_file  # noqa: E402
import fewshot  # noqa: E402
import prompt  # noqa: E402
import searx  # noqa: E402
import store  # noqa: E402
import validate  # noqa: E402

MAX_ATTEMPTS = 3

import re

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_NOISE_PHRASES = (
    "the site owner hides the web page description",
)
_TECH_HINTS = ("wiki", "github", "arch linux", "gentoo", "void linux", "wayland", "linux", "man ", "hyprland", "package")

def clean_snippets(raw: object, pkg: str, max_blocks: int = 3, searx_lang: str = "en") -> str:
    """Lọc nhiễu, chấm điểm độ liên quan và cắt gọn chuỗi snippet SearXNG trước khi đưa vào Pha B.

    Args:
        raw: Chuỗi Markdown thô từ cache SearXNG (các mục ngăn cách bằng dòng bắt đầu với '### ').
        pkg: Tên gói phần mềm đang cần dịch (dùng để cộng điểm ưu tiên khi khớp trong snippet).
        max_blocks: Số đoạn kết quả tối đa được giữ lại sau khi lọc và xếp hạng.
        searx_lang: Mã ngôn ngữ truy vấn SearXNG; nếu bắt đầu bằng 'en' sẽ bật lọc ký tự CJK.

    Returns:
        Chuỗi Markdown gồm tối đa max_blocks đoạn sạch nhất, nối bằng dòng trống;
        trả về "" nếu đầu vào rỗng, sai kiểu hoặc bị lọc sạch hết.
    """
    if not isinstance(raw, str) or not raw.strip():
        return ""
    blocks = [b.strip() for b in re.split(r"(?m)^###\s+", raw.strip()) if b.strip()]
    pkg_low = pkg.lower()
    scored: list[tuple[int, int, str]] = []
    for idx, blk in enumerate(blocks):
        low = blk.lower()
        if any(p in low for p in _NOISE_PHRASES):
            continue
        # Chặn snippet tiếng Trung (vd: 4+ ký tự CJK) khi đang truy vấn bằng tiếng Anh.
        if searx_lang.startswith("en") and len(_CJK_RE.findall(blk)) >= 4:
            continue
        score = 0
        if pkg_low and pkg_low in low:
            score += 3
        if any(h in low for h in _TECH_HINTS):
            score += 2
        scored.append((score, idx, f"### {blk}"))

    scored.sort(key=lambda t: (-t[0], t[1]))
    return "\n\n".join(b for _, _, b in scored[:max_blocks])

def normalize_pkg(raw: object) -> str:
    """Chuẩn hóa tên gói từ phản hồi LLM (bỏ khoảng trắng và dấu nháy/backtick bao ngoài)."""
    if raw is None:
        return ""
    return str(raw).strip().strip("`'\"")


def map_results_by_pkg(items: list[dict], raw_results: object) -> dict[str, dict]:
    """Ánh xạ danh sách results từ LLM về tên gói chuẩn trong items."""
    if not isinstance(raw_results, list):
        return {}

    by_exact: dict[str, dict] = {}
    by_lower: dict[str, list[dict]] = {}
    for row in raw_results:
        if not isinstance(row, dict):
            continue
        key = normalize_pkg(row.get("name") or row.get("pkg"))
        if not key:
            continue
        by_exact[key] = row
        by_lower.setdefault(key.lower(), []).append(row)

    mapped: dict[str, dict] = {}
    used_ids: set[int] = set()
    unmatched: list[tuple[str, str]] = []

    # Bước 1: khớp chính xác sau khi chuẩn hóa.
    for item in items:
        target = item["pkg"]
        target_norm = normalize_pkg(target)
        hit = by_exact.get(target_norm)
        if hit is not None:
            mapped[target] = hit
            used_ids.add(id(hit))
        else:
            unmatched.append((target, target_norm))

    # Bước 2: fallback không phân biệt hoa/thường khi không trùng và không mơ hồ.
    lower_counts = Counter(norm.lower() for _, norm in unmatched)
    for target, target_norm in unmatched:
        low = target_norm.lower()
        if lower_counts[low] != 1:
            continue
        cands = [row for row in by_lower.get(low, []) if id(row) not in used_ids]
        if len(cands) == 1:
            mapped[target] = cands[0]
            used_ids.add(id(cands[0]))

    return mapped


def safe_load_snippets(raw_json: str):
    """Giải mã snippets_json an toàn."""
    if not raw_json:
        return None
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    return data if data else None


class SearxPrefetcher:
    """Luồng nền duy nhất chạy SearXNG (tự tạo SearxCache & httpx.Client trong cùng thread)."""

    def __init__(
        self,
        cache_file: Path,
        searx_url: str,
        searx_limit: int,
        searx_lang: str,
        searx_delay: float,
        searx_engines: str,
        searx_down: threading.Event,
        log,
    ) -> None:
        self._cache_file = cache_file
        self._searx_url = searx_url
        self._searx_limit = searx_limit
        self._searx_lang = searx_lang
        self._searx_delay = searx_delay
        self._searx_engines = searx_engines
        self._searx_down = searx_down
        self._log = log

        self._task_q: queue.Queue[tuple[str, str, str, str] | None] = queue.Queue()
        self._res_q: queue.Queue[tuple[str, str, str, str, int, str]] = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._finished_sent = False
        self._queued = 0
        self._done = 0
        self._submitted_keys: set[tuple[str, str, str]] = set()

        self._thread = threading.Thread(target=self._run, name="searx-prefetch", daemon=True)
        self._thread.start()

    def submit(self, repo_id: str, name: str, desc_hash: str, query: str) -> bool:
        key = (repo_id, name, desc_hash)
        with self._lock:
            if self._stop.is_set() or self._finished_sent or key in self._submitted_keys:
                return False
            self._submitted_keys.add(key)
            self._queued += 1
        self._task_q.put((repo_id, name, desc_hash, query))
        return True

    def drain(self) -> list[tuple[str, str, str, str, int, str]]:
        items: list[tuple[str, str, str, str, int, str]] = []
        while True:
            try:
                items.append(self._res_q.get_nowait())
            except queue.Empty:
                break
        return items

    def progress(self) -> tuple[int, int]:
        with self._lock:
            return self._done, self._queued

    def finish(self) -> None:
        with self._lock:
            if self._finished_sent:
                return
            self._finished_sent = True
        self._task_q.put(None)

    def abort(self) -> None:
        self._stop.set()
        self.finish()

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout=timeout)

    def _run(self) -> None:
        cache = searx.SearxCache(self._cache_file)
        with httpx.Client() as client:
            while not self._stop.is_set():
                task = self._task_q.get()
                if task is None:
                    break
                repo_id, name, desc_hash, q = task
                if self._stop.is_set():
                    break

                if self._searx_down.is_set():
                    self._res_q.put((repo_id, name, desc_hash, "", 0, "searx_down"))
                    with self._lock:
                        self._done += 1
                    continue

                try:
                    snippets = searx.search_context(
                        cache, client, self._searx_url, q,
                        self._searx_limit, self._searx_lang, self._searx_delay, self._searx_engines,
                        name=name,
                    )
                    sn_json = json.dumps(snippets, ensure_ascii=False) if snippets else ""
                    self._res_q.put((repo_id, name, desc_hash, sn_json, 1, ""))
                except httpx.ConnectError:
                    self._searx_down.set()
                    self._log("Cảnh báo: SearXNG không kết nối được, bỏ qua các truy vấn còn lại.", err=True)
                    self._res_q.put((repo_id, name, desc_hash, "", 0, "searx_down"))
                except Exception as exc:  # noqa: BLE001
                    err_msg = f"{type(exc).__name__}: {exc}"
                    self._log(f"  [prefetch lỗi {repo_id}/{name}] q='{q}' -> {err_msg}", err=True)
                    self._res_q.put((repo_id, name, desc_hash, "", 0, err_msg))

                with self._lock:
                    self._done += 1


def drain_prefetch(conn, prefetcher: SearxPrefetcher | None) -> int:
    if prefetcher is None:
        return 0
    updates = prefetcher.drain()
    if not updates:
        return 0
    with conn:
        for repo_id, name, desc_hash, sn_json, fetched, fetch_error in updates:
            conn.execute(
                """
                UPDATE search_queue
                SET snippets_json=?, fetched=?, fetch_error=?
                WHERE repo_id=? AND name=? AND desc_hash=?
                """,
                (sn_json, fetched, fetch_error, repo_id, name, desc_hash),
            )
    return len(updates)


def wait_and_drain(conn, prefetcher: SearxPrefetcher | None, log) -> None:
    if prefetcher is None:
        return
    prefetcher.finish()
    t0 = time.perf_counter()
    last_log = 0.0
    while prefetcher.is_alive():
        drain_prefetch(conn, prefetcher)
        prefetcher.join(timeout=0.5)
        done, total = prefetcher.progress()
        now = time.perf_counter()
        if prefetcher.is_alive() and now - last_log >= 2.0:
            log(f"[prefetch] đang chờ SearXNG hoàn tất: {done}/{total}")
            last_log = now
    drain_prefetch(conn, prefetcher)
    done, total = prefetcher.progress()
    if total:
        log(f"[prefetch] hoàn tất {done}/{total} truy vấn (thời gian chờ thêm: {time.perf_counter() - t0:.2f}s)")


def call_llm_batch(
    ctx: dict,
    phase_label: str,
    repo_id: str,
    batch: list[dict],
    payload: list[dict],
    allow_search: bool,
    batch_idx: int,
    total_batches: int,
) -> tuple[dict[str, dict] | None, str, float]:
    """Gọi LM Studio 1 lần duy nhất cho 1 batch (không dính SearXNG).

    Trả về: (mapped_results hoặc None nếu lỗi, error_msg, thời_gian_giây).
    """
    t0 = time.perf_counter()
    log = ctx["log"]
    with ctx["active_lock"]:
        ctx["active_batches"] += 1
        active_now = ctx["active_batches"]
    log(
        f"[chạy] [{phase_label}] batch #{batch_idx}/{total_batches} "
        f"({repo_id}, {len(batch)} gói) [đang chạy: {active_now}]"
    )

    cfg = ctx["cfg"]
    tags = {t for r in batch for t in r["tags"].split(",") if t}
    shots = fewshot.select_shots(ctx["pool"], tags, ctx["shot_limit"])

    try:
        data = chat_json(
            ctx["client"],
            ctx["base_url"],
            ctx["model"],
            prompt.build_system_prompt(cfg, allow_search),
            prompt.build_user_text(cfg, shots, payload,allow_search),
            prompt.build_schema(allow_search),
            ctx["timeout"],
            ctx["reasoning"] if allow_search else ctx.get("reasoning_b", ctx["reasoning"]),
        )
        raw_results = data.get("results", []) if isinstance(data, dict) else []
        mapped = map_results_by_pkg(payload, raw_results)
        return mapped, "", time.perf_counter() - t0
    except Exception as exc:  # noqa: BLE001
        return None, f"LLM lỗi: {type(exc).__name__}: {exc}", time.perf_counter() - t0
    finally:
        with ctx["active_lock"]:
            ctx["active_batches"] -= 1


def build_batches(rows: list[dict], batch_size: int) -> list[tuple[str, list[dict]]]:
    batches: list[tuple[str, list[dict]]] = []
    for scope in sorted({t["repo_id"] for t in rows}):
        scoped = [t for t in rows if t["repo_id"] == scope]
        batches += [(scope, scoped[i:i + batch_size]) for i in range(0, len(scoped), batch_size)]
    return batches


def error_bucket(msg: str) -> str:
    """Rút gọn chuỗi lỗi để gom nhóm báo cáo."""
    if not msg:
        return "(không rõ)"
    if msg.startswith("LLM lỗi:") or msg.startswith("Pha B: LLM lỗi:"):
        return msg.split("\n", 1)[0][:100]
    return msg.replace("\n", " ")[:100]


def summarize_errors(conn, report_path: Path) -> None:
    """In thống kê lỗi + số gói đang chờ pha B và xuất báo cáo TSV."""
    need_search_cnt = conn.execute(
        "SELECT COUNT(*) FROM items WHERE status='need_search'"
    ).fetchone()[0]
    rows = conn.execute(
        """
        SELECT repo_id, name, status, attempts,
               COALESCE(last_error, '') AS last_error,
               COALESCE(tags, '') AS tags,
               COALESCE(src_desc, '') AS src_desc
        FROM items
        WHERE status='failed' OR (status IN ('pending', 'need_search') AND COALESCE(last_error, '') != '')
        ORDER BY status, repo_id, name
        """
    ).fetchall()

    if need_search_cnt:
        print(f"Còn chờ pha B (need_search): {need_search_cnt} gói")

    if not rows:
        if report_path.exists():
            report_path.unlink()
        print("Báo cáo lỗi: không có gói lỗi nào.")
        return

    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t")
        writer.writerow(["scope", "name", "status", "attempts", "last_error", "tags", "src_desc"])
        for r in rows:
            writer.writerow([
                r["repo_id"],
                r["name"],
                r["status"],
                r["attempts"],
                r["last_error"].replace("\t", " ").replace("\n", " "),
                r["tags"],
                r["src_desc"].replace("\t", " ").replace("\n", " "),
            ])

    status_counts = Counter(r["status"] for r in rows)
    reason_counts = Counter(error_bucket(r["last_error"]) for r in rows)
    print(
        f"Báo cáo lỗi: {len(rows)} gói "
        f"(failed={status_counts.get('failed', 0)}, "
        f"pending_lỗi={status_counts.get('pending', 0)}, "
        f"need_search_lỗi={status_counts.get('need_search', 0)}) -> {report_path}"
    )
    print("  Phân loại lỗi:")
    for reason, cnt in reason_counts.most_common(10):
        print(f"    - {cnt:4d}x  {reason}")
    max_preview = 20
    print(f"  Danh sách ({min(len(rows), max_preview)}/{len(rows)} gói):")
    for r in rows[:max_preview]:
        print(
            f"    - [{r['repo_id']}/{r['name']}] ({r['status']}, thử={r['attempts']}) "
            f"{error_bucket(r['last_error'])}"
        )
    if len(rows) > max_preview:
        print(f"    ... xem thêm {len(rows) - max_preview} gói trong {report_path}")


def resolve_int_setting(cli_val: int, env_key: str, default: int, min_val: int = 1) -> tuple[int, str]:
    if cli_val > 0:
        return max(min_val, cli_val), f"CLI ({cli_val})"
    raw = os.environ.get(env_key, "").strip()
    if raw:
        return max(min_val, int(raw)), f"env {env_key}={raw}"
    return max(min_val, default), f"mặc định ({default})"


def sync_inputs(distro: str, catalogs: list[str], profiles_dir: Path) -> None:
    (INPUT_DIR / distro).mkdir(parents=True, exist_ok=True)
    for cat in catalogs:
        src = profiles_dir / f"{cat}.tsv"
        if src.exists():
            shutil.copy2(src, INPUT_DIR / distro / f"{cat}.tsv")
        elif not (INPUT_DIR / distro / f"{cat}.tsv").exists():
            raise SystemExit(f"Thiếu catalog {src}")


def load_phase_b_rows(conn, scope_keys: set[tuple[str, str]] | None, limit: int = 0) -> list[dict]:
    rows = conn.execute(
        """
        SELECT i.repo_id, i.name, i.src_desc, i.tags, i.desc_hash, i.attempts AS a_attempts,
               q.search_query, q.snippets_json, q.fetched, q.fetch_error,
               q.fallback_ok, q.fallback_desc, q.fallback_note, q.attempts AS b_attempts
        FROM items i
        JOIN search_queue q
          ON q.repo_id = i.repo_id AND q.name = i.name AND q.desc_hash = i.desc_hash
        WHERE i.status = 'need_search'
        ORDER BY i.repo_id, i.name
        """
    ).fetchall()
    out = [dict(r) for r in rows]
    if scope_keys is not None:
        out = [r for r in out if (r["repo_id"], r["name"]) in scope_keys]
    if limit > 0:
        out = out[:limit]
    return out


def retry_failed_items(conn) -> tuple[int, int]:
    """Reset gói failed: gói đã có snippet SearXNG hợp lệ quay thẳng về pha B, còn lại về pha A."""
    to_phase_b = conn.execute(
        """
        SELECT i.repo_id, i.name
        FROM items i
        JOIN search_queue q
          ON q.repo_id = i.repo_id AND q.name = i.name AND q.desc_hash = i.desc_hash
        WHERE i.status = 'failed' AND q.fetched = 1 AND q.snippets_json != ''
        """
    ).fetchall()
    b_keys = [(r["repo_id"], r["name"]) for r in to_phase_b]
    b_set = set(b_keys)

    all_failed = conn.execute(
        "SELECT repo_id, name FROM items WHERE status = 'failed'"
    ).fetchall()
    a_keys = [(r["repo_id"], r["name"]) for r in all_failed if (r["repo_id"], r["name"]) not in b_set]

    with conn:
        for repo_id, name in b_keys:
            conn.execute(
                "UPDATE items SET status='need_search', last_error='' WHERE repo_id=? AND name=?",
                (repo_id, name),
            )
            conn.execute(
                "UPDATE search_queue SET attempts=0 WHERE repo_id=? AND name=?",
                (repo_id, name),
            )
        for repo_id, name in a_keys:
            conn.execute("DELETE FROM search_queue WHERE repo_id=? AND name=?", (repo_id, name))
            conn.execute(
                "UPDATE items SET status='pending', attempts=0, last_error='' WHERE repo_id=? AND name=?",
                (repo_id, name),
            )
    return len(a_keys), len(b_keys)


def run_phase_a(
    ctx: dict,
    conn,
    paths,
    pending: list,
    batch_size: int,
    concurrency: int,
    prefetcher: SearxPrefetcher | None,
) -> set[tuple[str, str]]:
    """Chạy pha A cho tập pending. Trả về tập (repo_id, name) đã đẩy sang pha B."""
    log = ctx["log"]
    cfg = ctx["cfg"]
    allow_search = ctx["search"]
    active = ctx["model"]
    keys = {(r["repo_id"], r["name"]) for r in pending}
    queued_for_b: set[tuple[str, str]] = set()
    phase_t0 = time.perf_counter()

    log(f"=== PHA A: {len(pending)} gói pending (allow_search={allow_search}) ===")
    for round_no in range(1, MAX_ATTEMPTS + 1):
        todo = [
            dict(r)
            for r in conn.execute("SELECT * FROM items WHERE status='pending' ORDER BY repo_id, name")
            if (r["repo_id"], r["name"]) in keys
        ]
        if not todo:
            break
        batches = build_batches(todo, batch_size)
        total_batches = len(batches)
        done_batches = 0
        round_t0 = time.perf_counter()
        phase_label = f"Pha A L{round_no}"
        log(f"[{phase_label}] {len(todo)} gói, {total_batches} batch")

        searx_cache_a = searx.SearxCache(paths.searx_cache_file) if allow_search else None
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            future_map = {}
            for idx, (scope, batch) in enumerate(batches, 1):
                payload = []
                for r in batch:
                    it = {"name": r["name"], "desc": r["src_desc"], "note": r["src_note"], "tags": r["tags"]}
                    if searx_cache_a is not None:
                        cached = searx_cache_a.list_for_name(r["name"])
                        if cached:
                            it["cached_search"] = [
                                {"query": c["query"], "snippets": clean_snippets(c["snippets"], r["name"], max_blocks=2, searx_lang=searx_lang)}
                                for c in cached
                            ]
                    payload.append(it)
                fut = pool.submit(
                    call_llm_batch, ctx, phase_label, scope, batch, payload,
                    allow_search, idx, total_batches,
                )
                future_map[fut] = (idx, scope, batch)

            for fut in as_completed(future_map):
                batch_idx, scope, batch = future_map[fut]
                mapped, llm_err, elapsed_s = fut.result()
                done_batches += 1
                ok_count = 0
                to_b_count = 0
                fail_count = 0
                err_lines: list[str] = []
                to_prefetch: list[tuple[str, str, str, str]] = []

                t_save = time.perf_counter()
                with conn:
                    for r in batch:
                        if mapped is None:
                            err_msg = llm_err
                            new_attempts = int(r["attempts"] or 0) + 1
                            final = new_attempts >= MAX_ATTEMPTS
                            fail_count += 1
                            conn.execute(
                                "UPDATE items SET attempts=?, status=?, last_error=? "
                                "WHERE repo_id=? AND name=?",
                                (new_attempts, "failed" if final else "pending", err_msg, scope, r["name"]),
                            )
                            tag = "FAILED" if final else f"retry {new_attempts}/{MAX_ATTEMPTS}"
                            err_lines.append(f"  [{scope}/{r['name']}] ({tag}) {err_msg}")
                            continue

                        entry = mapped.get(r["name"])
                        if entry is None:
                            err_msg = "thiếu trong phản hồi"
                            new_attempts = int(r["attempts"] or 0) + 1
                            final = new_attempts >= MAX_ATTEMPTS
                            fail_count += 1
                            conn.execute(
                                "UPDATE items SET attempts=?, status=?, last_error=? "
                                "WHERE repo_id=? AND name=?",
                                (new_attempts, "failed" if final else "pending", err_msg, scope, r["name"]),
                            )
                            tag = "FAILED" if final else f"retry {new_attempts}/{MAX_ATTEMPTS}"
                            err_lines.append(f"  [{scope}/{r['name']}] ({tag}) {err_msg}")
                            continue

                        raw_q = entry.get("search_query")
                        q = searx.normalize_query(str(raw_q)) if (allow_search and raw_q) else ""
                        if allow_search and q:
                            try:
                                fb_desc, fb_note = validate.validate_entry(entry, cfg, r["src_desc"])
                                fb_ok = 1
                            except ValueError:
                                fb_desc, fb_note, fb_ok = "", "", 0
                            conn.execute(
                                "UPDATE items SET status='need_search', last_error='' "
                                "WHERE repo_id=? AND name=?",
                                (scope, r["name"]),
                            )
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO search_queue
                                    (repo_id, name, desc_hash, search_query, snippets_json, fetched, fetch_error,
                                     fallback_ok, fallback_desc, fallback_note, attempts)
                                VALUES (?, ?, ?, ?, '', 0, '', ?, ?, ?, 0)
                                """,
                                (scope, r["name"], r["desc_hash"], q, fb_ok, fb_desc, fb_note),
                            )
                            to_prefetch.append((scope, r["name"], r["desc_hash"], q))
                            queued_for_b.add((scope, r["name"]))
                            to_b_count += 1
                            continue

                        try:
                            desc, note = validate.validate_entry(entry, cfg, r["src_desc"])
                            out_note = " ".join(str(entry.get("note") if "desc_overlay" in entry else (entry.get("out_note") or "")).replace("\t", " ").replace("\n", " ").split())
                            conn.execute(
                                "UPDATE items SET status='done', desc=?, note=?, desc_overlay=?, note_overlay=?, out_note=?, model=?, last_error='' "
                                "WHERE repo_id=? AND name=?",
                                (desc, note, desc, note, out_note, active, scope, r["name"]),
                            )
                            ok_count += 1
                        except ValueError as exc:
                            err_msg = str(exc)
                            new_attempts = int(r["attempts"] or 0) + 1
                            final = new_attempts >= MAX_ATTEMPTS
                            fail_count += 1
                            conn.execute(
                                "UPDATE items SET attempts=?, status=?, last_error=? "
                                "WHERE repo_id=? AND name=?",
                                (new_attempts, "failed" if final else "pending", err_msg, scope, r["name"]),
                            )
                            tag = "FAILED" if final else f"retry {new_attempts}/{MAX_ATTEMPTS}"
                            err_lines.append(f"  [{scope}/{r['name']}] ({tag}) {err_msg}")

                for item_q in to_prefetch:
                    if prefetcher is not None:
                        prefetcher.submit(*item_q)
                drain_prefetch(conn, prefetcher)
                if ok_count > 0:
                    store.dump_jsonl(conn, paths.cache_file)
                save_s = time.perf_counter() - t_save

                pf_info = ""
                if prefetcher is not None:
                    pf_done, pf_total = prefetcher.progress()
                    pf_info = f", prefetch={pf_done}/{pf_total}"

                wall_s = time.perf_counter() - round_t0
                eta_s = (wall_s / done_batches) * (total_batches - done_batches)
                log(
                    f"[xong {done_batches}/{total_batches}] [{phase_label}] batch #{batch_idx}/{total_batches} "
                    f"({scope}, {len(batch)} gói): {ok_count} ok, {to_b_count}->B, {fail_count} lỗi "
                    f"— {elapsed_s:.2f}s [save={save_s:.2f}s{pf_info}] (còn ~{eta_s:.0f}s)"
                )
                for line in err_lines:
                    log(line)

        log(f"Kết thúc [{phase_label}] trong {time.perf_counter() - round_t0:.2f}s")

    log(f"Hoàn tất PHA A trong {time.perf_counter() - phase_t0:.2f}s (đẩy sang pha B: {len(queued_for_b)} gói)")
    return queued_for_b


def run_phase_b(
    ctx: dict,
    conn,
    paths,
    scope_keys: set[tuple[str, str]] | None,
    limit: int,
    batch_size_b: int,
    concurrency: int,
) -> None:
    """Chạy pha B với search_context đã nạp sẵn trong search_queue."""
    log = ctx["log"]
    cfg = ctx["cfg"]
    active = ctx["model"]
    phase_t0 = time.perf_counter()

    initial_rows = load_phase_b_rows(conn, scope_keys, limit)
    if not initial_rows:
        log("=== PHA B: không có gói need_search nào ===")
        return

    b_keys = {(r["repo_id"], r["name"]) for r in initial_rows}
    log(f"=== PHA B: {len(initial_rows)} gói need_search (batch_b={batch_size_b}) ===")

    # Bước B0: gói không có snippet (kết quả rỗng/SearXNG lỗi) nhưng đã có bản nháp pha A hợp lệ -> chốt thẳng.
    fb_promoted = 0
    with conn:
        for r in initial_rows:
            snippets = safe_load_snippets(r["snippets_json"])
            if not snippets and r["fallback_ok"]:
                conn.execute(
                    "UPDATE items SET status='done', desc=?, note=?, desc_overlay=?, note_overlay=?, model=?, last_error='' "
                    "WHERE repo_id=? AND name=?",
                    (r["fallback_desc"], r["fallback_note"], r["fallback_desc"], r["fallback_note"], active, r["repo_id"], r["name"]),
                )
                conn.execute(
                    "DELETE FROM search_queue WHERE repo_id=? AND name=?",
                    (r["repo_id"], r["name"]),
                )
                fb_promoted += 1
    if fb_promoted:
        store.dump_jsonl(conn, paths.cache_file)
        log(f"[Pha B] Chốt thẳng {fb_promoted} gói dùng bản nháp pha A (SearXNG không có kết quả/bỏ qua)")

    fb_after_err = 0
    for round_no in range(1, MAX_ATTEMPTS + 1):
        todo = load_phase_b_rows(conn, b_keys, 0)
        if not todo:
            break
        batches = build_batches(todo, batch_size_b)
        total_batches = len(batches)
        done_batches = 0
        round_t0 = time.perf_counter()
        phase_label = f"Pha B L{round_no}"
        log(f"[{phase_label}] {len(todo)} gói, {total_batches} batch")

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            future_map = {}
            for idx, (scope, batch) in enumerate(batches, 1):
                payload: list[dict] = []
                for r in batch:
                    item = {"name": r["name"], "desc": r["src_desc"], "note": r["src_note"], "tags": r["tags"]}
                    snippets = safe_load_snippets(r["snippets_json"])
                    if snippets:
                        item["search_context"] = snippets
                    payload.append(item)
                fut = pool.submit(
                    call_llm_batch, ctx, phase_label, scope, batch, payload,
                    False, idx, total_batches,
                )
                future_map[fut] = (idx, scope, batch)

            for fut in as_completed(future_map):
                batch_idx, scope, batch = future_map[fut]
                mapped, llm_err, elapsed_s = fut.result()
                done_batches += 1
                ok_count = 0
                fb_count = 0
                fail_count = 0
                err_lines: list[str] = []

                t_save = time.perf_counter()
                with conn:
                    for r in batch:
                        err_msg = ""
                        if mapped is None:
                            err_msg = llm_err
                        else:
                            entry = mapped.get(r["name"])
                            if entry is None:
                                err_msg = "thiếu trong phản hồi"
                            else:
                                try:
                                    desc, note = validate.validate_entry(entry, cfg, r["src_desc"])
                                    out_note = " ".join(str(entry.get("note") if "desc_overlay" in entry else (entry.get("out_note") or "")).replace("\t", " ").replace("\n", " ").split())
                                    conn.execute(
                                        "UPDATE items SET status='done', desc=?, note=?, desc_overlay=?, note_overlay=?, out_note=?, model=?, last_error='' "
                                        "WHERE repo_id=? AND name=?",
                                        (desc, note, desc, note, out_note, active, scope, r["name"]),
                                    )
                                    conn.execute(
                                        "DELETE FROM search_queue WHERE repo_id=? AND name=?",
                                        (scope, r["name"]),
                                    )
                                    ok_count += 1
                                    continue
                                except ValueError as exc:
                                    err_msg = str(exc)

                        new_b_attempts = int(r["b_attempts"] or 0) + 1
                        final = new_b_attempts >= MAX_ATTEMPTS
                        full_err = f"Pha B: {err_msg}"
                        if final and r["fallback_ok"]:
                            conn.execute(
                                "UPDATE items SET status='done', desc=?, note=?, desc_overlay=?, note_overlay=?, model=?, last_error='' "
                                "WHERE repo_id=? AND name=?",
                                (r["fallback_desc"], r["fallback_note"], r["fallback_desc"], r["fallback_note"], active, scope, r["name"]),
                            )
                            conn.execute(
                                "DELETE FROM search_queue WHERE repo_id=? AND name=?",
                                (scope, r["name"]),
                            )
                            ok_count += 1
                            fb_count += 1
                            fb_after_err += 1
                            err_lines.append(
                                f"  [{scope}/{r['name']}] (fallback pha A sau {new_b_attempts} lượt lỗi) {err_msg}"
                            )
                        else:
                            fail_count += 1
                            conn.execute(
                                "UPDATE items SET status=?, attempts=?, last_error=? "
                                "WHERE repo_id=? AND name=?",
                                ("failed" if final else "need_search", new_b_attempts, full_err, scope, r["name"]),
                            )
                            conn.execute(
                                "UPDATE search_queue SET attempts=? WHERE repo_id=? AND name=?",
                                (new_b_attempts, scope, r["name"]),
                            )
                            tag = "FAILED" if final else f"retry {new_b_attempts}/{MAX_ATTEMPTS}"
                            err_lines.append(f"  [{scope}/{r['name']}] ({tag}) {full_err}")

                if ok_count > 0:
                    store.dump_jsonl(conn, paths.cache_file)
                save_s = time.perf_counter() - t_save
                wall_s = time.perf_counter() - round_t0
                eta_s = (wall_s / done_batches) * (total_batches - done_batches)
                log(
                    f"[xong {done_batches}/{total_batches}] [{phase_label}] batch #{batch_idx}/{total_batches} "
                    f"({scope}, {len(batch)} gói): {ok_count} ok ({fb_count} fb), {fail_count} lỗi "
                    f"— {elapsed_s:.2f}s [save={save_s:.2f}s] (còn ~{eta_s:.0f}s)"
                )
                for line in err_lines:
                    log(line)

        log(f"Kết thúc [{phase_label}] trong {time.perf_counter() - round_t0:.2f}s")

    log(
        f"Hoàn tất PHA B trong {time.perf_counter() - phase_t0:.2f}s "
        f"(fallback pha A: {fb_promoted} do thiếu snippet, {fb_after_err} do pha B lỗi)"
    )


def run_llm(args, cfg, conn, paths, override, src_by_name) -> None:
    load_env_file(ROOT_DIR / "provider.env")
    base_url = os.environ.get("LMSTUDIO_URL", "").rstrip("/")
    model = os.environ.get("LMSTUDIO_OVERLAY_MODEL", "") or os.environ.get("LMSTUDIO_MODEL", "")
    if not base_url or not model:
        raise SystemExit("Thiếu LMSTUDIO_URL hoặc LMSTUDIO_MODEL trong provider.env")
    api_key = os.environ.get("LMSTUDIO_API_KEY", "")

    batch_size, batch_src = resolve_int_setting(args.batch_size, "LMSTUDIO_BATCH_SIZE", 8)
    batch_size_b = max(1, args.batch_size_b or batch_size)
    concurrency, conc_src = resolve_int_setting(args.concurrency, "LMSTUDIO_CONCURRENCY", 2)

    do_a = args.phase in ("all", "a")
    do_b = args.phase in ("all", "b")

    pending = (
        conn.execute("SELECT * FROM items WHERE status='pending' ORDER BY repo_id, name").fetchall()
        if do_a else []
    )
    if args.limit and pending:
        pending = pending[: args.limit]

    existing_b_rows = load_phase_b_rows(conn, None, 0) if do_b or (do_a and not args.no_search) else []
    if not pending and not (do_b and existing_b_rows):
        print("Không có gói pending hoặc need_search cần xử lý.")
        return

    print_lock = threading.Lock()

    def log(msg: str, err: bool = False) -> None:
        with print_lock:
            print(msg, file=sys.stderr if err else sys.stdout, flush=True)

    allow_search = not args.no_search
    client = httpx.Client(headers=build_headers(api_key))
    active = ensure_model_loaded(
        client, base_url, model,
        int(os.environ.get("LMSTUDIO_CONTEXT_LENGTH", "8192")),
        os.environ.get("LMSTUDIO_AUTOLOAD", "0") == "1",
    )
    log(
        f"Cấu hình: model={active}, phase={args.phase}, "
        f"batch_a={batch_size} [{batch_src}], batch_b={batch_size_b}, "
        f"song song={concurrency} [{conc_src}], search={allow_search}"
    )

    searx_down = threading.Event()
    prefetcher: SearxPrefetcher | None = None
    if allow_search and (do_a or existing_b_rows):
        prefetcher = SearxPrefetcher(
            cache_file=paths.searx_cache_file,
            searx_url=os.environ.get("SEARX_URL", "http://localhost:8888").rstrip("/"),
            searx_limit=int(os.environ.get("SEARX_LIMIT", "3")),
            searx_lang=os.environ.get("SEARX_LANGUAGE", "en"),
            searx_delay=float(os.environ.get("SEARX_DELAY", "0.8")),
            searx_engines=os.environ.get("SEARX_ENGINES", "").strip(),
            searx_down=searx_down,
            log=log,
        )

    ctx = {
        "cfg": cfg,
        "pool": fewshot.build_shot_pool(override, src_by_name, cfg),
        "shot_limit": args.shots,
        "client": client,
        "base_url": base_url,
        "model": active,
        "timeout": float(os.environ.get("LMSTUDIO_TIMEOUT", "180")),
        "reasoning": os.environ.get("LMSTUDIO_REASONING_EFFORT", "").strip(),
        "reasoning_b": os.environ.get("LMSTUDIO_PHASE_B_REASONING_EFFORT", "").strip(),
        "search": allow_search,
        "active_lock": threading.Lock(),
        "active_batches": 0,
        "log": log,
    }

    run_t0 = time.perf_counter()
    try:
        # Đẩy sẵn các gói need_search chưa fetch từ lượt chạy trước vào luồng prefetch nền.
        pre_limit = args.limit if (args.limit and not pending and do_b) else 0
        if prefetcher is not None and existing_b_rows:
            seed_rows = existing_b_rows[:pre_limit] if pre_limit else existing_b_rows
            seeded = 0
            for r in seed_rows:
                if r["fetched"] == 0 and r["search_query"]:
                    if prefetcher.submit(r["repo_id"], r["name"], r["desc_hash"], r["search_query"]):
                        seeded += 1
            if seeded:
                log(f"[prefetch] nạp sẵn {seeded} truy vấn need_search tồn từ lượt trước")

        queued_for_b: set[tuple[str, str]] = set()
        if do_a and pending:
            queued_for_b = run_phase_a(ctx, conn, paths, pending, batch_size, concurrency, prefetcher)

        # Chờ prefetch hoàn tất trước khi vào pha B (hoặc để lưu kết quả nếu chỉ chạy --phase a).
        if prefetcher is not None:
            wait_and_drain(conn, prefetcher, log)

        if do_b:
            if args.limit and do_a and pending:
                run_phase_b(ctx, conn, paths, queued_for_b, 0, batch_size_b, concurrency)
            else:
                run_phase_b(ctx, conn, paths, None, args.limit if args.limit else 0, batch_size_b, concurrency)
    except KeyboardInterrupt:
        log("\nĐã nhận Ctrl+C: đang dừng prefetch và lưu các kết quả SearXNG đã tải xong...", err=True)
        if prefetcher is not None:
            prefetcher.abort()
            drain_prefetch(conn, prefetcher)
            prefetcher.join(timeout=2.0)
        raise
    finally:
        if prefetcher is not None:
            prefetcher.finish()
            drain_prefetch(conn, prefetcher)
            prefetcher.join(timeout=2.0)
        client.close()

    log(f"Tổng thời gian LLM: {time.perf_counter() - run_t0:.2f}s")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--distro", default=DEFAULT_DISTRO)
    ap.add_argument("--lang", default=DEFAULT_LANG, help="Mã ngôn ngữ (vi). Cần config/overlay_desc/<lang>.toml")
    ap.add_argument("--catalog", action="append", help="Lặp lại để chọn catalog (mặc định official + community)")
    ap.add_argument("--limit", type=int, default=0, help="Chỉ xử lý N gói pending/need_search (smoke test)")
    ap.add_argument("--batch-size", type=int, default=0)
    ap.add_argument("--batch-size-b", type=int, default=0, help="Batch size riêng cho pha B (0 = dùng batch-size)")
    ap.add_argument("--concurrency", type=int, default=0)
    ap.add_argument("--shots", type=int, default=30)
    ap.add_argument("--phase", choices=("all", "a", "b"), default="all", help="Chạy cả A+B, chỉ A, hoặc chỉ B")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--no-search", action="store_true")
    ap.add_argument("--export-only", action="store_true")
    ap.add_argument("--no-sync-input", action="store_true")
    ap.add_argument("--include-existing", action="store_true", help="Do not skip packages already present in overlay TSV")
    args = ap.parse_args()

    paths = resolve_overlay_paths(args.distro, args.lang)
    cfg = prompt.load_lang_config(paths.config_toml, args.lang, taxonomy_path=paths.config_toml.parent.parent / "taxonomy.toml")
    catalogs = args.catalog or [f"{args.distro}-official", f"{args.distro}-community"]

    if not args.no_sync_input:
        sync_inputs(args.distro, catalogs, paths.profiles_dir)

    override = fewshot.read_override(paths.override_file)
    override_keys = set() if args.include_existing else {(r["scope"], r.get("repo_id", ""), r["name"]) for r in override}
    conn = store.connect(paths.db_file)

    src_by_name: dict[str, dict] = {}
    for cat in catalogs:
        rows = store.read_catalog_tsv(INPUT_DIR / args.distro / f"{cat}.tsv")
        store.sync_items(conn, args.distro, cat, rows, override_keys)
        for r in rows:
            src_by_name.setdefault(r["pkg"], {"src_desc": r["desc"], "tags": r["tags"]})
    restored = store.hydrate_from_jsonl(conn, paths.cache_file)
    cleaned = store.cleanup_search_queue(conn)
    print(f"Hydrate cache: khôi phục {restored} mục từ {paths.cache_file.name}" + (f"; dọn {cleaned} mục search_queue cũ" if cleaned else ""))

    if args.retry_failed:
        n_a, n_b = retry_failed_items(conn)
        print(f"Retry failed: {n_a} gói về pha A, {n_b} gói (đã có snippet) về thẳng pha B")

    if not args.export_only:
        run_llm(args, cfg, conn, paths, override, src_by_name)

    n_cache = store.dump_jsonl(conn, paths.cache_file)
    n_out = store.export_tsv(conn, [] if args.include_existing else override, paths.dist_file, args.distro)
    stats = dict(conn.execute("SELECT status, COUNT(*) FROM items GROUP BY status").fetchall())
    print(f"Cache {n_cache} dòng; xuất {n_out} dòng -> {paths.dist_file}")
    print(f"Thống kê: {stats}")

    error_report_path = paths.db_file.with_name(f"{paths.db_file.stem}-errors.tsv")
    summarize_errors(conn, error_report_path)


if __name__ == "__main__":
    main()
