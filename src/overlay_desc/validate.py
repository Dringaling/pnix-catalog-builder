"""Kiểm tra đầu ra LLM cho overlay desc/note."""

from __future__ import annotations

import re

_WS = re.compile(r"\s+")


def clean(text: object) -> str:
    return _WS.sub(" ", str(text or "")).strip()


def validate_entry(entry: dict, cfg: dict) -> tuple[str, str]:
    """Trả về (desc, note) đã làm sạch hoặc ném ValueError."""
    raw_desc = str(entry.get("desc") or "")
    raw_note = str(entry.get("note") or "")
    for label, raw in (("desc", raw_desc), ("note", raw_note)):
        if "\t" in raw or "\n" in raw or "\r" in raw:
            raise ValueError(f"{label} chứa tab/xuống dòng")
    desc = clean(raw_desc)
    note = clean(raw_note)
    if not desc:
        raise ValueError("desc rỗng")
    if len(desc) > int(cfg["desc_max"]) * 1.25:
        raise ValueError(f"desc quá dài ({len(desc)})")
    if len(note) > int(cfg["note_max"]) * 1.25:
        raise ValueError(f"note quá dài ({len(note)})")
    pattern = cfg.get("required_chars_regex", "")
    if pattern and len(desc.split()) >= 5 and not re.search(pattern, desc, re.I):
        raise ValueError("desc không có ký tự đặc trưng của ngôn ngữ đích")
    return desc, note
