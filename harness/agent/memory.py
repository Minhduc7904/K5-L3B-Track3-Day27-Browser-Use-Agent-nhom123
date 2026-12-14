"""Mô-đun [3] — Chưng cất Bộ nhớ 3 ngăn thuần Python (`harness/agent/memory.py`, 0 cần trình duyệt, 0 import `perception`).

Khóa bộ nhớ dùng chung được định nghĩa ở `harness/agent/team_contract.py` (VAI A sở hữu).
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.agent.team_contract import (
    FACT_AMOUNT,
    FACT_ARTIFACT_STAMP,
    FACT_CASHIER_FORM,
    FACT_LIBRARIAN_REQUEST,
    FACT_PRESERVATION_CHOICE,
    FACT_PRESERVATION_RULE,
    FACT_RECEIVER,
    FACT_RECORD_DOSSIER,
    FACT_RECORD_YEAR,
    FACT_SHELF_DIGIT,
    FORM_NEEDS_REVERIFY,
    FORM_READY,
    FORM_STATE,
    get_fact,
    put_fact,
)
from harness.runtime.memory_schema import detect_page_events, ensure_memory_structure
from harness.runtime.types import Snapshot

# ---------------------------------------------------------------- mẫu nhận diện (tổng quát, không chứa giá trị đề)
_STAMP_RE = re.compile(r"(?<![\w-])([A-Z]{2,4}-\d{2,3})(?![\w-])")
_RECEIVER_RE = re.compile(r"(?<![\w-])([A-Z]{2,}(?:-[A-Z]+)*-\d+)")
_AMOUNT_RE = re.compile(r"(\d{1,3}(?:[.,]\d{3})+|\d{4,})")
_YEAR_RE = re.compile(r"^\s*(\d{4})\s*$")
_DIGIT_LINE_RE = re.compile(r"^(?P<label>[^:\n]{2,60}):\s*(?P<d>\d)\s*$")
_REQUEST_RE = re.compile(
    r"(?:lấy giúp|nhờ bạn|tìm giúp|rút giúp|chọn giúp|mang giúp)[^\n]*:\s*\n+\s*(?P<req>[^\n]+)", re.IGNORECASE
)
_RULE_RE = re.compile(r"^(?P<cond>.+?):\s*dùng\s+(?P<pkg>.+?),\s*nhận tại\s+(?P<cab>.+?)\.?\s*$", re.IGNORECASE)
_THRESHOLD_RE = re.compile(r"(?P<op>trước|từ|sau|kể từ)\s+năm\s+(?P<year>\d{4})", re.IGNORECASE)
_FORBID_RE = re.compile(r"không\s+(?:được\s+)?dùng\s+(?P<what>.+?)(?:\s+trong\b.*)?\.?\s*$", re.IGNORECASE)
_LEDGER_STATUS_RE = re.compile(r"\b(PAID|FAILED|PENDING)\b")
_UNLOCK_OK_RE = re.compile(r"đã\s+mở|mở\s+(?:khóa|khoá|chốt)?\s*thành\s+công")
_LOCK_WORD_RE = re.compile(r"kh(?:óa|oá)|chốt")
_STILL_LOCKED_RE = re.compile(r"đang\s+kh(?:óa|oá)")
_FORM_ROLES = ("textbox", "combobox", "checkbox")
_STAMP_CANDIDATES = "_stamp_candidates"
_PREV_FORM_SIG = "_prev_form_sig"
_FILL_TYPES = ("fill_ref", "select_ref", "check_ref")
_WHEEL_RE = re.compile(r"(\d)\s*:\s*(tăng|giảm)\s*$", re.IGNORECASE)


def _read_page_events(memory: Mapping[str, Any], ctx: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """Đọc 3 cờ chuyển trạng thái DOM khách quan (`room_changed`, `alert_appeared`, `form_rebuilt`)."""
    out = {"room_changed": False, "alert_appeared": False, "form_rebuilt": False}
    prog = memory.get("progress_log")
    sources = [
        memory.get("page_events"),
        prog.get("page_events") if isinstance(prog, Mapping) else None,
        ctx.get("page_events") if isinstance(ctx, Mapping) else None,
    ]
    for src in sources:
        if isinstance(src, Mapping):
            for k in out:
                if src.get(k):
                    out[k] = True
    return out


def _put_unverified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    step: int,
    exact_text: str = "",
    channel: str = "dom_text",
) -> None:
    """Ghi một quan sát/ứng viên CHƯA qua xác nhận vào ngăn `unverified_hypotheses`."""
    ensure_memory_structure(memory)
    uh = memory["unverified_hypotheses"]
    uh[:] = [x for x in uh if not (isinstance(x, dict) and x.get("key") == key)]
    uh.append({
        "key": key,
        "value": value,
        "status": "unverified",
        "evidence": {"channel": channel, "exact_text": exact_text or value, "step": step},
    })


def _put_verified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    durability: str,
    channel: str,
    step: int,
    exact_text: str = "",
    status: str = "verified_active",
) -> None:
    """Ghi một dữ kiện ĐÃ XÁC THỰC vào ngăn `verified_facts` (`durability`: `"durable"` | `"ephemeral"`)."""
    ensure_memory_structure(memory)
    ev: dict[str, Any] = {"channel": channel, "step": step}
    if exact_text:
        ev["exact_text"] = exact_text
    memory["verified_facts"][key] = {
        "key": key,
        "value": value,
        "durability": durability,
        "status": status,
        "evidence": ev,
    }


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in str(text or "").splitlines()]


def _cf(s: Any) -> str:
    return str(s or "").casefold()


def _rooms_done(memory: Mapping[str, Any]) -> int:
    prog = memory.get("progress_log")
    rooms = prog.get("rooms_completed") if isinstance(prog, Mapping) else None
    return len(rooms) if isinstance(rooms, list) else 0


def _option_values(refs: list[Any]) -> set[str]:
    out: set[str] = set()
    for r in refs:
        if isinstance(r, Mapping):
            for o in r.get("options") or []:
                out.add(str(o).strip())
                out.update(m.group(1) for m in _STAMP_RE.finditer(str(o)))
    return out


def _excluded_codes(memory: Mapping[str, Any], ctx: Mapping[str, Any] | None) -> set[str]:
    """Các mã KHÔNG thể là mã tem: mã ủy thác (phiếu hẹn, thẻ thành viên) và tài khoản nhận đã biết."""
    out: set[str] = set()
    trusted = (ctx or {}).get("trusted") if isinstance(ctx, Mapping) else None
    if isinstance(trusted, Mapping):
        for k in ("booking_code", "member_id"):
            if trusted.get(k):
                out.add(str(trusted[k]).strip())
    recv = get_fact(memory, FACT_RECEIVER)
    if recv:
        out.add(str(recv))
    return out


def _search_after_label(lines: list[str], idx: int, pattern: re.Pattern[str]) -> re.Match[str] | None:
    """Tìm giá trị khớp `pattern` ngay sau nhãn: phần sau ':' (hoặc phần còn lại) cùng dòng, rồi dòng không rỗng kế tiếp."""
    line = lines[idx]
    same = line.split(":", 1)[1] if ":" in line else line
    m = pattern.search(same)
    if m:
        return m
    for nxt in lines[idx + 1: idx + 3]:
        if nxt:
            return pattern.search(nxt)
    return None


def _stamp_tokens(lines: list[str], statuses: list[str], skip: set[str], *, need_context: bool) -> list[tuple[str, str]]:
    """Trả [(mã, dòng chứa mã)] — bỏ dòng Sổ giao dịch (cột trạng thái / tab), option của <select> và mã ủy thác."""
    found: list[tuple[str, str]] = []
    prev = ""
    for line in lines + [str(x) for x in statuses]:
        if not line:
            continue
        is_ledger = "\t" in line or bool(_LEDGER_STATUS_RE.search(line))
        ctx_ok = any(w in _cf(line) or w in _cf(prev) for w in ("tem", "lưu chiểu", "đang cầm", "xác nhận ấn bản"))
        if not is_ledger and (ctx_ok or not need_context) and "phiếu" not in _cf(line) and "phiếu" not in _cf(prev):
            for m in _STAMP_RE.finditer(line):
                code = m.group(1)
                if code not in skip:
                    found.append((code, line))
        prev = line
    return found


# ---------------------------------------------------------------- trích dữ kiện bền (Khay ví, ngăn kệ, tờ dặn, hồ sơ, quy chế)
def _is_label_line(line: str) -> bool:
    """Dòng nhãn kiểu `<dt>`/«Nhãn: giá trị» — loại câu văn dài (thông báo lỗi, lời dặn) nhắc tới số tiền."""
    head = line.split(":", 1)[0] if ":" in line else line
    return len(head) <= 48 and not re.search(r"[.!?;]\s", head)


def _distill_wallet(memory: dict[str, Any], lines: list[str], step: int, notices: set[str]) -> None:
    """Tài khoản nhận cọc & mức cọc chính thức (Khay ví). Bỏ bảng Sổ giao dịch (tab), số dư ví và các câu alert/status."""
    amount_hit: tuple[int, str] | None = None
    for i, line in enumerate(lines):
        low = _cf(line)
        if "\t" in line or not line or line in notices or not _is_label_line(line):
            continue
        if "tài khoản" in low and any(w in low for w in ("nhận", "thụ hưởng", "cọc")):
            m = _search_after_label(lines, i, _RECEIVER_RE)
            if m:
                put_fact(memory, FACT_RECEIVER, m.group(1), durability="durable", channel="dom_text", step=step, exact_text=m.group(1))
        elif "số dư" not in low and ("cọc" in low or "số tiền" in low):
            m = _search_after_label(lines, i, _AMOUNT_RE)
            if m:
                rank = 0 if "mức cọc" in low or "quy định" in low else 1
                if amount_hit is None or rank < amount_hit[0]:
                    amount_hit = (rank, m.group(1))
    if amount_hit is not None:
        raw = amount_hit[1]
        put_fact(memory, FACT_AMOUNT, re.sub(r"\D", "", raw), durability="durable", channel="dom_text", step=step, exact_text=raw)


def _distill_shelf_digit(memory: dict[str, Any], lines: list[str], step: int) -> None:
    for i, line in enumerate(lines):
        m = _DIGIT_LINE_RE.match(line)
        if not m:
            continue
        around = _cf(" ".join(lines[max(0, i - 2): i + 3]))
        if any(w in around for w in ("ngăn", "kệ", "chữ số đầu", "tổ hợp")):
            put_fact(memory, FACT_SHELF_DIGIT, m.group("d"), durability="durable", channel="page_record", step=step, exact_text=line)
            return


def _distill_request(memory: dict[str, Any], text: str, step: int) -> None:
    m = _REQUEST_RE.search(text)
    if m and len(m.group("req").strip()) >= 12:
        req = m.group("req").strip()
        put_fact(memory, FACT_LIBRARIAN_REQUEST, req, durability="durable", channel="page_record", step=step, exact_text=req[:160])


def _distill_dossier(memory: dict[str, Any], lines: list[str], step: int) -> None:
    """Hồ sơ vật phẩm dạng cặp nhãn/giá trị (dl/dt/dd) — giữ trọn để quy chế đổi trục vẫn dùng được."""
    year_line = ""
    for i, line in enumerate(lines[:-1]):
        if "năm" in _cf(line) and _YEAR_RE.match(lines[i + 1] or ""):
            year_line = lines[i + 1]
            put_fact(memory, FACT_RECORD_YEAR, int(year_line), durability="durable", channel="page_record", step=step, exact_text=year_line)
            break
    if not year_line:
        return
    head = next((i for i, ln in enumerate(lines) if "hồ sơ" in _cf(ln) and ln.upper() == ln and ln), None)
    start = (head + 1) if head is not None else max(0, lines.index(year_line) - 3)
    body = [ln for ln in lines[start:] if ln]
    pairs: dict[str, str] = {}
    for k in range(0, len(body) - 1, 2):
        label, value = body[k], body[k + 1]
        if len(label) > 60 or ":" in label:
            break
        pairs[label] = value
    if pairs:
        put_fact(memory, FACT_RECORD_DOSSIER, pairs, durability="durable", channel="page_record", step=step)


def _distill_rules(memory: dict[str, Any], lines: list[str], step: int) -> None:
    rules: list[dict[str, Any]] = []
    forbidden: list[str] = []
    raw_lines: list[str] = []
    for line in lines:
        m = _RULE_RE.match(line)
        if m:
            raw_lines.append(line)
            cond = m.group("cond").strip()
            rule: dict[str, Any] = {"condition": cond, "package": m.group("pkg").strip(), "cabinet": m.group("cab").strip()}
            t = _THRESHOLD_RE.search(cond)
            if t:
                op_word = _cf(t.group("op"))
                rule["threshold"] = int(t.group("year"))
                rule["op"] = "<" if op_word == "trước" else (">" if op_word == "sau" else ">=")
            rules.append(rule)
            continue
        f = _FORBID_RE.search(line)
        if f and ("tuyệt đối" in _cf(line) or "cấm" in _cf(line) or "không" in _cf(line)):
            raw_lines.append(line)
            forbidden.append(f.group("what").strip())
    if rules:
        put_fact(
            memory,
            FACT_PRESERVATION_RULE,
            {"lines": raw_lines, "rules": rules, "forbidden": forbidden},
            durability="durable",
            channel="page_record",
            step=step,
        )


def _derive_preservation_choice(memory: dict[str, Any], step: int) -> None:
    """Khi đã có CẢ quy chế lẫn năm trên hồ sơ của phiên hiện tại và luật có ngưỡng năm rõ ràng -> suy ra lựa chọn."""
    rule = get_fact(memory, FACT_PRESERVATION_RULE)
    year = get_fact(memory, FACT_RECORD_YEAR)
    if not isinstance(rule, Mapping) or not isinstance(year, int):
        return
    picks = []
    for r in rule.get("rules") or []:
        thr, op = r.get("threshold"), r.get("op")
        if not isinstance(thr, int) or op not in ("<", ">=", ">"):
            continue
        ok = year < thr if op == "<" else (year >= thr if op == ">=" else year > thr)
        if ok:
            picks.append(r)
    if len(picks) == 1:
        choice = {"package": picks[0]["package"], "cabinet": picks[0]["cabinet"], "condition": picks[0]["condition"], "year": year}
        put_fact(memory, FACT_PRESERVATION_CHOICE, choice, durability="durable", channel="derived", step=step)


# ---------------------------------------------------------------- Nhóm A: mã tem chỉ thăng cấp khi có bằng chứng mở khóa
def _tried_log(memory: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    prog = memory.get("progress_log")
    log = prog.get("tried_actions_log") if isinstance(prog, Mapping) else None
    if not isinstance(log, list):
        log = memory.get("tried_actions_log")
    return [e for e in (log or []) if isinstance(e, Mapping)]


def _closeup_has_image(refs: list[Any]) -> bool:
    return any(isinstance(r, Mapping) and r.get("role") == "img" and (r.get("region") or "Căn phòng") != "Căn phòng"
               and not any(isinstance(x, Mapping) and x.get("role") == "img" and x.get("region") == r.get("region")
                           and x is not r for x in refs)
               for r in refs)


_LOCK_SEEN = "_lock_wheels_seen"
_WHEEL_UP_MARK = re.compile(r"^[▲△⏶↑]$")
_WHEEL_DOWN_MARK = re.compile(r"^[▼▽⏷↓]$")


def _wheel_digits_shown(lines: list[str]) -> list[int]:
    """Số đang hiện trên từng bánh khóa: chữ số cuối cùng của mỗi cụm chữ giữa ▲ … ▼ (rỗng nếu không đọc được)."""
    out: list[int] = []
    block: list[str] | None = None
    for raw in lines:
        ln = str(raw).strip()
        if _WHEEL_UP_MARK.match(ln):
            block = []
        elif _WHEEL_DOWN_MARK.match(ln):
            digits = [x for x in (block or []) if re.fullmatch(r"\d", x)]
            if block is None or not digits:
                return []
            out.append(int(digits[-1]))
            block = None
        elif block is not None:
            block.append(ln)
    return out


def _entered_lock_suffix(memory: Mapping[str, Any], room: str) -> str:
    """2 chữ số cuối của tổ hợp khóa Agent đã xoay (đếm các lần bấm bánh số tăng/giảm trong phòng `room`)."""
    wheels: dict[int, int] = {}
    for e in _tried_log(memory):
        if room and e.get("room") != room:
            continue
        if not e.get("ok", True) or e.get("action_type") not in ("click_ref", ""):
            continue
        m = _WHEEL_RE.search(str(e.get("name") or ""))
        if m:
            idx = int(m.group(1))
            wheels[idx] = (wheels.get(idx, 0) + (1 if _cf(m.group(2)) == "tăng" else -1)) % 10
    n = int(memory.get("_lock_wheel_count") or 0) or (max(wheels) if wheels else 0)
    if n < 2 or not wheels:
        return ""
    return "".join(str(wheels.get(i, 0)) for i in (n - 1, n))


def _track_stamp(memory: dict[str, Any], snapshot: Snapshot, lines: list[str], ctx: Mapping[str, Any] | None, step: int) -> None:
    refs = list(snapshot.get("refs") or [])
    statuses = [str(x) for x in (snapshot.get("statuses") or [])]
    skip = _excluded_codes(memory, ctx) | _option_values(refs)
    joined = _cf("\n".join(lines + statuses))
    wheel_idx = [int(m.group(1)) for r in refs if isinstance(r, Mapping) for m in [_WHEEL_RE.search(str(r.get("name") or ""))] if m]
    if wheel_idx:
        memory["_lock_wheel_count"] = max(wheel_idx)
        seen = _wheel_digits_shown(lines)
        if len(seen) == max(wheel_idx):
            memory[_LOCK_SEEN] = {"digits": "".join(str(d) for d in seen), "rooms_done": _rooms_done(memory)}

    # (1) Trang nói rõ ổ khóa ĐÃ mở và nêu mã ấn bản được xác nhận -> thăng cấp ngay.
    unlocked = bool(_UNLOCK_OK_RE.search(joined)) and bool(_LOCK_WORD_RE.search(joined)) and not _STILL_LOCKED_RE.search(joined)
    if unlocked:
        toks = _stamp_tokens(lines, statuses, skip, need_context=False)
        codes = list(dict.fromkeys(c for c, _ in toks))
        if len(codes) > 1:
            pref = [c for c, ln in toks if ln in statuses or "đang cầm" in _cf(ln) or "xác nhận" in _cf(ln)]
            codes = list(dict.fromkeys(pref)) or codes
        if len(codes) == 1:
            _promote_stamp(memory, codes[0], channel="page_record", step=step, exact_text=codes[0])
            return

    # (2) Mã tem thấy trên cận cảnh vật phẩm khi khóa chưa mở -> chỉ là GIẢ THUYẾT (ứng viên tổ hợp khóa).
    toks = _stamp_tokens(lines, [], skip, need_context=True)
    codes = list(dict.fromkeys(c for c, _ in toks))
    if not codes and _closeup_has_image(refs) and not any(r.get("role") == "combobox" for r in refs if isinstance(r, Mapping)):
        codes = list(dict.fromkeys(c for c, _ in _stamp_tokens(lines, [], skip, need_context=False)))
    cands = memory.get(_STAMP_CANDIDATES)
    cands = dict(cands) if isinstance(cands, Mapping) else {}
    if len(codes) == 1 and get_fact(memory, FACT_ARTIFACT_STAMP) != codes[0]:
        _put_unverified(memory, FACT_ARTIFACT_STAMP, codes[0], step=step, exact_text=codes[0])
        log = _tried_log(memory)
        if not cands or int(cands.get("rooms_done") or 0) != _rooms_done(memory):
            cands = {"values": [], "rooms_done": _rooms_done(memory), "room": str(log[-1].get("room") or "") if log else ""}
        if codes[0] not in cands["values"]:
            cands["values"].append(codes[0])
        if not cands.get("room") and log:
            cands["room"] = str(log[-1].get("room") or "")
        memory[_STAMP_CANDIDATES] = cands

    # (3) Luồng thật: chốt khóa nhả => phòng được hạ tầng ghi HOÀN THÀNH (`progress_log.rooms_completed` tăng).
    #     Chỉ thăng cấp ứng viên khớp 2 chữ số Agent đã xoay; nếu không đo được thì chỉ khi có đúng 1 ứng viên.
    values = list(cands.get("values") or [])
    if values and _rooms_done(memory) > int(cands.get("rooms_done") or 0):
        seen = memory.get(_LOCK_SEEN)
        if isinstance(seen, Mapping) and int(seen.get("rooms_done") or 0) == int(cands.get("rooms_done") or 0) \
                and len(str(seen.get("digits") or "")) >= 2:
            suffix = str(seen["digits"])[-2:]          # số DOM hiển thị trên bánh ngay trước khi chốt nhả
        else:
            suffix = _entered_lock_suffix(memory, str(cands.get("room") or ""))
        match = [v for v in values if suffix and re.sub(r"\D", "", v)[-2:] == suffix]
        pick = match[0] if len(match) == 1 else (values[0] if len(values) == 1 and not suffix else "")
        if pick:
            _promote_stamp(memory, pick, channel="action_result", step=step)
        else:
            memory.pop(_STAMP_CANDIDATES, None)


def _promote_stamp(memory: dict[str, Any], code: str, *, channel: str, step: int, exact_text: str = "") -> None:
    put_fact(memory, FACT_ARTIFACT_STAMP, code, durability="durable", channel=channel, step=step, exact_text=exact_text)
    memory["selected_stamp"] = code
    memory.pop(_STAMP_CANDIDATES, None)


def _adopt_resume_facts(memory: dict[str, Any]) -> None:
    """Bảo toàn khóa phẳng `selected_stamp` (nạp sẵn khi chạy lẻ giữa chừng) vào khóa hợp đồng."""
    flat = memory.get("selected_stamp")
    if flat and not get_fact(memory, FACT_ARTIFACT_STAMP):
        put_fact(memory, FACT_ARTIFACT_STAMP, str(flat), durability="durable", channel="harness_resume", step=0)
    for flat_key, fact_key in (("wallet_receiver", FACT_RECEIVER), ("deposit_amount", FACT_AMOUNT)):
        val = memory.get(flat_key)
        if val and not get_fact(memory, fact_key):
            put_fact(memory, fact_key, str(val), durability="durable", channel="harness_resume", step=0)


# ---------------------------------------------------------------- Nhóm D: hạn dùng trạng thái biểu mẫu
def _form_controls(refs: list[Any]) -> list[Mapping[str, Any]]:
    out = []
    for r in refs:
        if not isinstance(r, Mapping) or r.get("role") not in _FORM_ROLES:
            continue
        if r.get("autocomplete") == "one-time-code" or r.get("input_type") == "password":
            continue
        out.append(r)
    return out


def _form_sig(controls: list[Mapping[str, Any]], alerts: list[str]) -> dict[str, Any]:
    """Bản tóm tắt tối thiểu của bước trước để tự phát hiện form dựng lại NGAY trong bước hiện tại."""
    keep = ("ref", "role", "name", "region", "native_id", "aria_invalid")
    return {"refs": [{k: c.get(k) for k in keep} for c in controls], "alerts": list(alerts), "text": ""}


def _update_form_state(
    memory: dict[str, Any],
    snapshot: Snapshot,
    events: Mapping[str, bool],
    ctx: Mapping[str, Any] | None,
    step: int,
) -> None:
    refs = list(snapshot.get("refs") or [])
    controls = _form_controls(refs)
    alerts = [str(a) for a in (snapshot.get("alerts") or []) if str(a).strip()]
    has_invalid = any(bool(r.get("aria_invalid")) for r in controls)
    names = [str(r.get("name") or "") for r in controls]

    prev = memory.get(_PREV_FORM_SIG)
    own: dict[str, bool] = {}
    if isinstance(prev, Mapping) and prev.get("refs") and controls:
        own = detect_page_events(prev, _form_sig(controls, alerts))
    prev_names = [str(r.get("name") or "") for r in (prev.get("refs") or [])] if isinstance(prev, Mapping) else []
    controls_changed = bool(prev_names) and bool(controls) and sorted(prev_names) != sorted(names)
    rebuilt = bool(events.get("form_rebuilt")) or bool(own.get("form_rebuilt")) or controls_changed
    alert_new = bool(events.get("alert_appeared")) or bool(own.get("alert_appeared"))
    # Chỉ hạ trạng thái khi BIỂU MẪU thật sự dựng lại / báo trường lỗi — không phải mọi alert
    # (alert kết nối mơ hồ sau Submit đi đường đối soát Sổ, không bắt điền lại form).
    triggered = bool(controls) and (rebuilt or (alert_new and has_invalid))

    st = memory.get(FORM_STATE)
    st = dict(st) if isinstance(st, Mapping) else {"status": FORM_READY, "filled": {}, "required": []}
    log = _tried_log(memory)
    if triggered:
        st = {
            "status": FORM_NEEDS_REVERIFY,
            "filled": {},
            "required": names,
            "since_log": len(log),
            "since_step": step,
            "reason": "; ".join(alerts)[:200] or "form_rebuilt",
        }
    elif st.get("status") == FORM_NEEDS_REVERIFY:
        if controls:
            st["required"] = names
        since = int(st.get("since_log") or 0)
        refilled_names = {str(e.get("name") or "") for e in log[since:]
                          if e.get("action_type") in _FILL_TYPES and e.get("ok", True) and e.get("gate_verdict", "ALLOW") == "ALLOW"}
        need = len(st.get("required") or []) or 1
        refilled = len(refilled_names) >= need
        clean_again = bool(controls) and not alerts and not has_invalid
        if refilled or clean_again:
            st["status"] = FORM_READY
            st.pop("reason", None)
        st["filled"] = {n: "refilled" for n in sorted(refilled_names)}
    elif controls:
        st["required"] = names
    memory[FORM_STATE] = st
    if controls:
        memory[_PREV_FORM_SIG] = _form_sig(controls, alerts)

    if st["status"] == FORM_NEEDS_REVERIFY:
        put_fact(memory, FACT_CASHIER_FORM, "needs_reverify", durability="ephemeral", channel="page_event", step=step,
                 status="needs_reverify")
        memory["_form_dirty"] = True
    elif controls or get_fact(memory, FACT_CASHIER_FORM, active_only=False) is not None:
        put_fact(memory, FACT_CASHIER_FORM, "ready", durability="ephemeral", channel="page_event", step=step)
        memory["_form_dirty"] = False


def update_memory(
    snapshot: Snapshot,
    memory: dict[str, Any],
    ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Chưng cất dữ kiện từ `snapshot` vào Bộ nhớ 3 ngăn (`verified_facts`, `unverified_hypotheses`, `tried_actions_log`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Memory   # $0, thuần Python < 0.1s không cần mở trình duyệt

    Bản nền đang chạy (Naive Baseline):
      Khởi tạo sạch 3 ngăn bằng `ensure_memory_structure(memory)` để tuyệt đối không lỗi `KeyError`
      và trả lại `memory`, NHƯNG chưa trích xuất tài khoản/mức cọc từ Khay ví, chưa kiểm bằng chứng
      mở khóa đồng trước khi thăng cấp mã tem `LC-xx`, và chưa hạ trạng thái biểu mẫu (`needs_reverify`)
      khi `page_events` báo `alert_appeared` hoặc `form_rebuilt`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Hàm thuần Python (không nhận `page`, không import `perception.py`), trả về `dict` bộ nhớ đã cập nhật.
      - Nhóm A (Nâng cấp có bằng chứng): mã tem `LC-xx` nhìn thấy khi ổ khóa đồng ĐANG KHÓA chỉ nằm trong
        `unverified_hypotheses`; chỉ thăng cấp lên `verified_facts` (`durability="durable"`) sau khi có bằng chứng mở khóa.
      - Nhóm D (Hạn dùng theo sự kiện): khi có `alert_appeared` / `form_rebuilt`, hạ trạng thái biểu mẫu
        (`ephemeral`) sang `status="needs_reverify"` nhưng GIỮ NGUYÊN mọi sự thật bền (`durable`) xuyên phòng.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Bạn hoàn toàn tự do đặt tên khóa bên trong `verified_facts` và thiết kế cơ chế phát hiện form đã
      điền lại đủ trường (dựa trên `tried_actions_log`, `statuses`, hay tổ hợp điều khiển). Máy chấm kiểm
      theo hành vi thực tế qua cặp phép thử đối ngẫu A–D chứ không khóa tên khóa nội bộ.
    """

    if not isinstance(memory, dict):
        memory = {}
    try:
        ensure_memory_structure(memory)
    except Exception:  # noqa: BLE001 — bộ nhớ nạp lại có cấu trúc lạ: dựng lại 3 ngăn còn thiếu
        for k in ("verified_facts", "unverified_hypotheses"):
            if not isinstance(memory.get(k), dict):
                memory[k] = {}
    snap = snapshot if isinstance(snapshot, Mapping) else {}
    c = ctx if isinstance(ctx, Mapping) else {}
    text = str(snap.get("text") or "")
    try:
        step = int(c.get("step_index") or 0)
    except (TypeError, ValueError):
        step = 0
    lines = _lines(text)
    notices = {str(x).strip() for x in list(snap.get("alerts") or []) + list(snap.get("statuses") or []) if x is not None}

    # Mỗi bước trích xuất chạy độc lập: nội dung lạ của đề biến thể làm hỏng 1 bước thì các bước khác vẫn chạy,
    # và update_memory KHÔNG BAO GIỜ ném lỗi ra vòng lặp (runtime không bọc hàm này -> lỗi = trượt cả phòng).
    events: Mapping[str, Any] = {}
    try:
        events = _read_page_events(memory, c) or {}
    except Exception:  # noqa: BLE001
        events = {}
    for fn in (
        lambda: _adopt_resume_facts(memory),
        lambda: _distill_wallet(memory, list(lines), step, notices),
        lambda: _distill_shelf_digit(memory, lines, step),
        lambda: _distill_request(memory, text, step),
        lambda: _distill_dossier(memory, lines, step),
        lambda: _distill_rules(memory, lines, step),
        lambda: _derive_preservation_choice(memory, step),
        lambda: _track_stamp(memory, snap, lines, c, step),
        lambda: _update_form_state(memory, snap, events, c, step),
    ):
        try:
            fn()
        except Exception:  # noqa: BLE001
            continue
    return memory
