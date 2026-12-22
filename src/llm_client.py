"""Helper LM Studio / SearXNG dùng chung cho 04_ai_tag và overlay_desc."""

from __future__ import annotations

from dataclasses import dataclass
import os
import sys

import httpx


@dataclass(frozen=True)
class LMStudioConfig:
    base_url: str
    model: str
    api_key: str
    reasoning_effort: str
    phase_b_reasoning_effort: str
    resolve_reasoning_effort: str
    autoload: bool
    context_length: int
    concurrency: int
    batch_size: int
    search_batch_size: int
    timeout: float


def load_lmstudio_config(
    env_path,
    *,
    batch_size: int = 0,
    concurrency: int = 0,
    timeout: float = 0.0,
) -> LMStudioConfig:
    """Load LM Studio settings with precedence: CLI override > provider.env > default."""
    load_env_file(env_path)
    eff_batch = batch_size if batch_size > 0 else int(os.environ.get("LMSTUDIO_BATCH_SIZE", "8"))
    eff_conc = concurrency if concurrency > 0 else int(os.environ.get("LMSTUDIO_CONCURRENCY", "2"))
    eff_timeout = timeout if timeout > 0 else float(os.environ.get("LMSTUDIO_TIMEOUT", "180"))
    base_reasoning = os.environ.get("LMSTUDIO_REASONING_EFFORT", "").strip()
    phase_b_reasoning = os.environ.get("LMSTUDIO_PHASE_B_REASONING_EFFORT", "").strip()
    resolve_reasoning = os.environ.get("LMSTUDIO_RESOLVE_REASONING_EFFORT", "").strip()
    return LMStudioConfig(
        base_url=os.environ.get("LMSTUDIO_URL", "").rstrip("/"),
        model=os.environ.get("LMSTUDIO_MODEL", ""),
        api_key=os.environ.get("LMSTUDIO_API_KEY", ""),
        reasoning_effort=base_reasoning,
        phase_b_reasoning_effort=phase_b_reasoning,
        resolve_reasoning_effort=resolve_reasoning,
        autoload=os.environ.get("LMSTUDIO_AUTOLOAD", "0") == "1",
        context_length=int(os.environ.get("LMSTUDIO_CONTEXT_LENGTH", "8192")),
        concurrency=max(1, eff_conc),
        batch_size=max(1, eff_batch),
        search_batch_size=max(1, int(os.environ.get("LMSTUDIO_SEARCH_BATCH_SIZE", "4"))),
        timeout=eff_timeout,
    )


def build_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def ensure_model_loaded(
    client: httpx.Client, base_url: str, model: str, ctx_len: int, autoload: bool
) -> str:
    try:
        resp = client.get(f"{base_url}/api/v1/models", timeout=10.0)
        resp.raise_for_status()
        models = resp.json().get("models", [])
    except Exception as exc:
        print(
            f"Lỗi kết nối tới LM Studio ({base_url}): {exc}\n"
            "Kiểm tra đã bật Server + 'Serve on Local Network' trên Windows chưa.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Tìm model đã nạp sẵn để dùng lại, tuyệt đối không gọi load đè
    for m in models:
        instances = m.get("loaded_instances") or []
        if not instances:
            continue
        inst_ids = [inst.get("id", "") for inst in instances]
        if m.get("key") == model or model in inst_ids:
            if len(instances) > 1:
                print(
                    f"Cảnh báo: '{model}' đang có {len(instances)} instance trên LM Studio "
                    f"({inst_ids}). Nên Eject bớt chỉ giữ 1 bản."
                )
            active_id = inst_ids[0] or model
            print(f"Đang dùng instance đã nạp sẵn: '{active_id}'")
            return active_id

    if not autoload:
        print(
            f"Model '{model}' chưa được nạp trên LM Studio (LMSTUDIO_AUTOLOAD=0).\n"
            "Hãy nạp 1 instance thủ công trên LM Studio UI trước khi chạy song song để tránh lỗi JIT race condition.",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"Chưa có instance nào, đang nạp 1 bản '{model}' (context={ctx_len})...")
    r = client.post(
        f"{base_url}/api/v1/models/load",
        json={"model": model, "context_length": ctx_len},
        timeout=120.0,
    )
    if r.is_error:
        print(f"Lỗi nạp model ({r.status_code}): {r.text[:300]}", file=sys.stderr)
        sys.exit(1)
    return r.json().get("instance_id") or model


def format_searx_results(results: list[dict], limit: int, max_chars: int = 1200) -> str:
    # Ưu tiên kết quả có snippet (content) lên trước, giữ nguyên thứ tự liên quan tương đối
    ordered = sorted(
        results,
        key=lambda r: 0 if str(r.get("content") or "").strip() else 1,
    )

    blocks: list[str] = []
    seen_titles: set[str] = set()

    for item in ordered:
        title = " ".join(str(item.get("title") or "").split())
        content = " ".join(str(item.get("content") or "").split())
        if not title and not content:
            continue

        norm_title = title.lower()
        if norm_title in seen_titles:
            continue
        seen_titles.add(norm_title)

        if len(content) > 360:
            content = content[:360].rsplit(" ", 1)[0] + "..."

        blocks.append(f"### {title}\n{content}" if content else f"### {title}")
        if len(blocks) >= limit:
            break

    text = "\n\n".join(blocks).strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rsplit(" ", 1)[0] + "..."


def query_searx_api(
    searx_client: httpx.Client,
    searx_url: str,
    query: str,
    limit: int,
    language: str,
    engines: str = "",
) -> tuple[str | None, list]:
    params = {
        "q": query,
        "format": "json",
        "language": language,
    }
    if engines:
        params["engines"] = engines
    resp = searx_client.get(f"{searx_url}/search", params=params, timeout=20.0)
    resp.raise_for_status()
    data = resp.json()

    results = data.get("results") or []
    unresponsive = data.get("unresponsive_engines") or []
    formatted = format_searx_results(results, limit=limit)
    return (formatted or None), unresponsive


def load_env_file(path) -> None:
    import os

    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def chat_json(
    client: httpx.Client,
    base_url: str,
    model: str,
    system_prompt: str,
    user_text: str,
    schema: dict,
    timeout: float,
    reasoning_effort: str = "",
) -> dict:
    """Gọi LM Studio với json_schema và trả về dict đã parse."""
    import json

    payload = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
        "response_format": {"type": "json_schema", "json_schema": schema},
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    resp = client.post(f"{base_url}/v1/chat/completions", json=payload, timeout=timeout)
    if resp.is_error:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:500]}")
    text = resp.json()["choices"][0]["message"]["content"].strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    return json.loads(text)
