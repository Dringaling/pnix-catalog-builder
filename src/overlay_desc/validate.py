"""Kiểm tra đầu ra LLM cho overlay desc/note."""

from __future__ import annotations

import re
import unicodedata

_WS = re.compile(r"\s+")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_URL_RE = re.compile(r"https?://", re.I)
_MD_HEADER_RE = re.compile(r"(?:^|\s)#{2,}\s")


def clean(text: object) -> str:
    # Chuẩn hóa NFC trước để tránh tiếng Việt dạng tổ hợp (NFD)
    # làm lệch len() và trượt required_chars_regex.
    s = unicodedata.normalize("NFC", str(text or ""))
    s = _CTRL.sub("", s)
    return _WS.sub(" ", s).strip()


def validate_entry(entry: dict, cfg: dict, src_desc: str = "") -> tuple[str, str]:
    """Return cleaned (desc_overlay, note_overlay) or raise ValueError."""
    raw_desc_obj = entry.get("desc_overlay") if "desc_overlay" in entry else entry.get("desc")
    raw_note_obj = entry.get("note_overlay") if "note_overlay" in entry else entry.get("note")
    if raw_desc_obj is not None and not isinstance(raw_desc_obj, str):
        raise ValueError("desc không phải chuỗi")
    if raw_note_obj is not None and not isinstance(raw_note_obj, str):
        raise ValueError("note không phải chuỗi")

    raw_desc = raw_desc_obj or ""
    raw_note = raw_note_obj or ""
    for label, raw in (("desc", raw_desc), ("note", raw_note)):
        if "\t" in raw or "\n" in raw or "\r" in raw:
            raise ValueError(f"{label} chứa tab/xuống dòng")

    desc = clean(raw_desc)
    note = clean(raw_note)
    if not desc:
        raise ValueError("desc rỗng")

    # Tránh lặp y nguyên desc vào note; làm rỗng luôn thay vì tốn lượt retry LLM.
    if note and note.casefold() == desc.casefold():
        note = ""

    desc_limit = int(int(cfg["desc_max"]) * 1.25)
    note_limit = int(int(cfg["note_max"]) * 1.25)
    if len(desc) > desc_limit:
        raise ValueError(f"desc quá dài ({len(desc)}>{desc_limit})")
    if len(note) > note_limit:
        raise ValueError(f"note quá dài ({len(note)}>{note_limit})")

    for label, val in (("desc", desc), ("note", note)):
        if not val:
            continue
        if _URL_RE.search(val):
            raise ValueError(f"{label} chứa URL")
        if _MD_HEADER_RE.search(val):
            raise ValueError(f"{label} chứa tiêu đề Markdown rác")

    forbidden = cfg.get("forbidden_chars_regex", "")
    if forbidden:
        for label, val in (("desc", desc), ("note", note)):
            if val and re.search(forbidden, val):
                raise ValueError(f"{label} chứa ký tự ngoài ngôn ngữ đích")

    pattern = cfg.get("required_chars_regex", "")
    if pattern:
        if len(desc.split()) >= 5 and not re.search(pattern, desc, re.I):
            raise ValueError("desc không có ký tự đặc trưng của ngôn ngữ đích")
        # Ngưỡng 6 từ cho note để giảm bắt nhầm khi note thiên về tên công nghệ/cờ lệnh.
        if len(note.split()) >= 6 and not re.search(pattern, note, re.I):
            raise ValueError("note không có ký tự đặc trưng của ngôn ngữ đích")

    src_clean = clean(src_desc)
    if src_clean and len(desc.split()) >= 3 and desc.casefold() == src_clean.casefold():
        if not (pattern and re.search(pattern, desc, re.I)):
            raise ValueError("desc giống nguyên bản gốc chưa dịch")

    return desc, note
