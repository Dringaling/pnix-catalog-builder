"""Shared parallel batch runner and (name, repo_id) result mapping for A/B phases."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import sys
import time
from typing import Callable


def normalize_name(raw: object) -> str:
    """Normalize package/profile name from LLM output."""
    if raw is None:
        return ""
    return str(raw).strip().strip("`'\"")


def map_results_by_key(
    items: list[dict],
    raw_results: object,
    name_field: str = "name",
) -> dict[tuple[str, str], dict]:
    """Map LLM result objects back to input (name, repo_id) keys."""
    if not isinstance(raw_results, list):
        return {}

    by_exact: dict[tuple[str, str], dict] = {}
    by_lower: dict[tuple[str, str], list[dict]] = {}
    for row in raw_results:
        if not isinstance(row, dict):
            continue
        name = normalize_name(row.get(name_field) or row.get("pkg"))
        repo_id = normalize_name(row.get("repo_id"))
        if not name:
            continue
        key = (name, repo_id)
        by_exact[key] = row
        by_lower.setdefault((name.lower(), repo_id.lower()), []).append(row)

    mapped: dict[tuple[str, str], dict] = {}
    used_ids: set[int] = set()
    for it in items:
        in_name = normalize_name(it.get(name_field) or it.get("pkg"))
        in_repo = normalize_name(it.get("repo_id"))
        key = (in_name, in_repo)
        cand = by_exact.get(key)
        if cand is not None and id(cand) not in used_ids:
            mapped[key] = cand
            used_ids.add(id(cand))
            continue
        cands = [r for r in by_lower.get((in_name.lower(), in_repo.lower()), ()) if id(r) not in used_ids]
        if len(cands) == 1:
            mapped[key] = cands[0]
            used_ids.add(id(cands[0]))
    return mapped


def run_batches_parallel(
    batches: list[list[dict]],
    call_fn: Callable[[list[dict]], object],
    on_batch: Callable[[int, int, list[dict], object, float], None],
    concurrency: int = 2,
    label: str = "Batch",
) -> None:
    """Execute batches concurrently and invoke on_batch for each completed batch."""
    total = len(batches)
    if total == 0:
        return

    workers = max(1, concurrency)
    batch_iter = iter(enumerate(batches, start=1))
    in_flight: dict[Future, tuple[int, list[dict], float]] = {}

    def submit_next(pool: ThreadPoolExecutor) -> bool:
        nxt = next(batch_iter, None)
        if nxt is None:
            return False
        idx, payload = nxt
        t0 = time.perf_counter()
        fut = pool.submit(call_fn, payload)
        in_flight[fut] = (idx, payload, t0)
        return True

    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            for _ in range(min(workers, total)):
                submit_next(pool)
            while in_flight:
                done_futs, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    idx, payload, t0 = in_flight.pop(fut)
                    dt = time.perf_counter() - t0
                    try:
                        raw = fut.result()
                        on_batch(idx, total, payload, raw, dt)
                    except Exception as exc:
                        print(f"  [Error {label} {idx}/{total}] {exc}", file=sys.stderr, flush=True)
                    submit_next(pool)
        except KeyboardInterrupt:
            for fut in in_flight:
                fut.cancel()
            raise
