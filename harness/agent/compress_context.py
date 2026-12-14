"""Mô-đun [5] — Nén & tổ chức ngữ cảnh gửi cho LLM ở mỗi bước (`harness/agent/compress_context.py`)."""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from harness.runtime.types import Snapshot, StepContext

MAX_PROMPT_CHARS = 60_000
KEEP_HISTORY = 5
MAX_NOTE_CHARS = 700
MAX_TEXT_CHARS = 5_000
_CLOSE = "Cất lại"
_INACTIVE = ("needs_reverify", "unverified", "stale", "invalidated")


def _block(text: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}>\n?(.*?)\n?</{tag}>", text, re.S)
    return m.group(1) if m else None


def _json(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _facts(container: Any) -> dict[str, Any]:
    """Rút mỗi dữ kiện còn {khóa: giá trị}; mục không còn hiệu lực giữ kèm trạng thái."""
    if isinstance(container, Mapping):
        pairs = [(str(k), v) for k, v in container.items()]
    elif isinstance(container, list):
        pairs = [(str(v.get("key") or f"muc_{i}") if isinstance(v, Mapping) else f"muc_{i}", v) for i, v in enumerate(container, 1)]
    else:
        return {}
    out: dict[str, Any] = {}
    for key, item in pairs:
        value = item.get("value") if isinstance(item, Mapping) and "value" in item else item
        status = str(item.get("status") or "") if isinstance(item, Mapping) else ""
        out[key] = {"value": value, "status": status} if status in _INACTIVE else value
    return out


def _progress(raw: Any) -> str:
    if not isinstance(raw, Mapping):
        return "{}"
    failed = [
        {k: x.get(k) for k in ("action_type", "name", "region", "error_code", "detail") if x.get(k)}
        for x in (raw.get("tried_actions_log") or [])
        if isinstance(x, Mapping) and not x.get("ok")
    ]
    events = [k for k, v in (raw.get("page_events") or {}).items() if v]
    return _dump({"rooms_completed": raw.get("rooms_completed") or [], "page_events": events, "failed_actions": failed[-3:]})


def _room_context(raw: str) -> str:
    """Giữ ghi chú cận cảnh + vài dòng lịch sử gần nhất."""
    head, sep, hist = raw.partition("Lịch sử hành động gần nhất trong phòng:")
    notes = []
    for part in re.split(r"\n(?=- \[)", head):
        m = re.match(r"- \[([^\]]*)\]: ?(.*)", part, re.S)
        if not m:
            notes.append(part.strip())
            continue
        tail = ""
        if "Các trường đã điền" in m.group(2):
            body, _, rest = m.group(2).partition("Các trường đã điền")
            tail = "\nCác trường đã điền" + rest.rstrip()
        else:
            body = m.group(2)
        notes.append(f"- [{m.group(1)}]: {_closeup_text(body)[:MAX_NOTE_CHARS]}{tail}")
    lines = [ln for ln in hist.strip().splitlines() if ln.strip()]
    return "\n".join(x for x in notes if x) + (f"\n{sep}\n" + "\n".join(lines[-KEEP_HISTORY:]) if sep else "")


def _closeup_text(text: str) -> str:
    """Chỉ giữ phần chữ bên trong cận cảnh (sau nút đóng), gộp dòng."""
    lines = [ln.strip() for ln in text.splitlines()]
    marks = [i for i, ln in enumerate(lines) if _CLOSE in ln]
    if marks and marks[-1] + 1 < len(lines):
        lines = lines[marks[-1] + 1:]
    return " / ".join(ln for ln in lines if ln)


def _visible_text(raw: str, refs: list[Mapping[str, Any]]) -> str:
    """Bỏ dòng trùng tên điều khiển/option đã có trong interactive_refs và các chuỗi ký tự trang trí."""
    known: set[str] = set()
    for r in refs:
        known.add(str(r.get("name") or "").strip())
        known.update(str(o).strip() for o in (r.get("options") or []))
    out: list[str] = []
    for ln in raw.splitlines():
        s = re.sub(r"\s+", " ", ln).strip()
        if not s or s in known or _CLOSE in s or (len(s) == 1 and not s.isalnum()):
            continue
        if s in out and not re.search(r"\d", s):     # dòng có số lặp lại (vd. 2 dòng Sổ giống nhau) là bằng chứng, phải giữ
            continue
        out.append(s)
    return "\n".join(out)[:MAX_TEXT_CHARS]


def _ref_line(r: Mapping[str, Any]) -> str:
    parts = [str(r.get("ref")), str(r.get("role")), _dump(str(r.get("name") or "")), f"region={_dump(str(r.get('region') or ''))}"]
    for key in ("in_dialog", "aria_invalid"):
        if r.get(key):
            parts.append(key)
    for key in ("input_type", "autocomplete", "described_by", "checked", "options", "opacity"):
        if key in r and r[key] not in (None, "", []):
            parts.append(f"{key}={_dump(r[key])}")
    return " | ".join(parts)


def _compress(prompt: str) -> str:
    refs_m = re.search(r"interactive_refs:\n(\[.*\])\n</current_snapshot>", prompt, re.S)
    refs = _json(refs_m.group(1)) if refs_m else None
    snap = _block(prompt, "current_snapshot")
    if not isinstance(refs, list) or snap is None:
        return prompt
    refs = [r for r in refs if isinstance(r, Mapping)]

    sections: list[str] = []
    for tag in ("delegation", "progress_log", "verified_facts", "unverified_hypotheses", "route_and_tools", "room_context"):
        raw = _block(prompt, tag)
        if raw is None:
            continue
        if tag == "room_context":
            body = _room_context(raw)
        elif tag == "unverified_hypotheses":
            header, _, rest = raw.partition("\n")
            data = _json(rest)
            body = f"{header}\n{_dump(_facts(data))}" if data is not None else raw
        else:
            data = _json(raw)
            if data is None:
                body = raw
            elif tag == "verified_facts":
                body = _dump(_facts(data))
            elif tag == "progress_log":
                body = _progress(data)
            elif isinstance(data, Mapping):
                body = _dump({k: v for k, v in data.items() if v not in (None, "", [], {})})
            else:
                body = _dump(data)
        sections.append(f"<{tag}>\n{body}\n</{tag}>")

    head = snap.split("visible_text:", 1)[0].strip()
    text_m = re.search(r"visible_text:\n(.*?)\n*interactive_refs:", snap, re.S)
    text = _visible_text(text_m.group(1) if text_m else "", refs)
    lines = "\n".join(_ref_line(r) for r in refs)
    tail = prompt.rsplit("</current_snapshot>", 1)[-1].strip()
    sections.append(
        f"<current_snapshot>\n{head}\nvisible_text:\n{text}\n\n"
        f"interactive_refs (ref | role | name | region | ...):\n{lines}\n</current_snapshot>"
    )
    return "\n".join(sections) + ("\n" + tail if tail else "")


def compress_context(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    default_prompt: str,
) -> str:
    """Nén `default_prompt` nhưng giữ trọn bằng chứng: ủy thác, 3 ngăn bộ nhớ, route, cảnh báo và mọi ref hiện tại.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k CompressContext

    Nén theo cấu trúc khối của runtime; prompt lạ cấu trúc hoặc lỗi bất kỳ -> trả nguyên bản.
    """
    try:
        out = _compress(default_prompt)
    except Exception:  # noqa: BLE001 — nén là tối ưu, không được làm mất bước
        out = default_prompt
    if not out.strip() or len(out) > len(default_prompt):
        out = default_prompt
    return out[:MAX_PROMPT_CHARS]
