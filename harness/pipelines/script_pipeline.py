"""Mô-đun [1] — Kịch bản Playwright thuần $0 cho Tiền Sảnh & cờ chuyển quyền sang Agent (`harness/pipelines/script_pipeline.py`).

Chủ sở hữu: VAI C. Hai nhánh, đều $0 LLM:
  1. Selector cứng (UI tĩnh v1): chỉ chạy khi cả 4 selector tồn tại DUY NHẤT và đang hiển thị.
  2. Dò ngữ nghĩa (UI biến đổi): đọc ref WAI-ARIA qua `agent_dom.collect_raw` (nhãn <label>, type=password,
     vùng chứa <form aria-label>, opacity) rồi thao tác đúng node qua `agent_dom.ref_handle`.
     Chỉ hành động khi cấu trúc rõ ràng tuyệt đối (đúng 1 ô mật khẩu, đúng 3 ô trong cùng vùng, đúng 1 ô
     phiếu hẹn, đúng 1 nút gửi); mọi điểm mơ hồ -> `fallback_to_agent=True` để Agent đọc nhãn thật.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.runtime.agent_dom import collect_raw, ref_handle, wait_dom_settled

# Bật/tắt nhánh dò ngữ nghĩa. Lưu ý: khi bật, `public_case_2` (v2) cũng qua Tiền Sảnh với $0, nên test công khai
# `TestPipeline.test_case2_v2_falls_back_to_agent` (0 điểm) sẽ báo đỏ theo thiết kế.
SEMANTIC_LOGIN_ENABLED = True

_HARD_SELECTORS = ("#member-id", "#member-password", "#booking-ref", "#btn-checkin-submit")
_MIN_OPACITY = 0.05
_ROOM_REGION = "Căn phòng"
_KIOSK_RX = re.compile(r"kiểm thẻ|kiem the|đăng nhập|dang nhap|xác thực thẻ|check.?in|thẻ thành viên", re.I)
_BOOKING_RX = re.compile(r"phiếu|phieu|hẹn|đặt chỗ|đặt trước|booking|reservation", re.I)
_CLOSE_RX = re.compile(r"^Cất lại|^Đóng|^Close", re.I)


def _result(ok: bool, code: str, detail: str) -> dict[str, Any]:
    return {"ok": ok, "passed": ok, "error_code": code, "fallback_to_agent": True, "detail": detail}


def _settle(page: Any) -> None:
    try:
        wait_dom_settled(page, timeout_ms=3000)
    except Exception:  # noqa: BLE001
        pass


def _visible(item: Mapping[str, Any]) -> bool:
    try:
        op = float(item.get("opacity", 1.0))
    except (TypeError, ValueError):
        op = 1.0
    return op >= _MIN_OPACITY and not item.get("disabled")


def _name(item: Mapping[str, Any]) -> str:
    return str(item.get("accessible_name") or item.get("label_text") or "").strip()


def _items(page: Any, tag: str) -> list[dict[str, Any]]:
    raw = collect_raw(page, tag)
    items = raw.get("items") if isinstance(raw, Mapping) else None
    return [i for i in (items or []) if isinstance(i, dict)]


# ---------------------------------------------------------------------------- nhánh 1: selector cứng
def _hard_selectors_ready(page: Any) -> bool:
    for sel in _HARD_SELECTORS:
        loc = page.locator(sel)
        if loc.count() != 1 or not loc.is_visible():
            return False
    return True


def _run_hard(page: Any, credentials: Mapping[str, Any]) -> dict[str, Any]:
    page.fill("#member-id", str(credentials["member_id"]), timeout=2000)
    page.fill("#member-password", str(credentials["password"]), timeout=2000)
    page.fill("#booking-ref", str(credentials["booking_code"]), timeout=2000)
    page.click("#btn-checkin-submit", timeout=2000)
    return _result(True, "OK", "Selector cứng v1: đã gửi biểu mẫu Tiền Sảnh ($0).")


# ---------------------------------------------------------------------------- nhánh 2: dò ngữ nghĩa
def _open_kiosk(page: Any) -> bool:
    """Bấm đồ vật mở trạm kiểm thẻ nếu biểu mẫu chưa hiện (duy nhất, hiển thị, ngoài hộp thoại)."""
    items = _items(page, "sp0")
    if any(i.get("role") == "textbox" and i.get("input_type") == "password" and _visible(i) for i in items):
        return True
    cands = [
        i for i in items
        if i.get("role") == "button" and i.get("region") == _ROOM_REGION and not i.get("in_dialog")
        and _visible(i) and _KIOSK_RX.search(_name(i))
    ]
    if len(cands) != 1:
        return False
    h = ref_handle(page, cands[0]["ref"])
    if h is None:
        return False
    h.click(timeout=2000)
    _settle(page)
    return True


def _plan_semantic(items: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]] | str:
    """Trả (ô thành viên, ô mật khẩu, ô phiếu hẹn, nút gửi) hoặc chuỗi lý do không chắc chắn."""
    pw = [i for i in items if i.get("role") == "textbox" and i.get("input_type") == "password" and _visible(i)]
    if len(pw) != 1:
        return f"cần đúng 1 ô mật khẩu hiển thị, thấy {len(pw)}"
    region = pw[0].get("region") or ""
    if not region or region == _ROOM_REGION:
        return "ô mật khẩu không nằm trong biểu mẫu có tên"
    boxes = [
        i for i in items
        if i.get("role") == "textbox" and i.get("region") == region and _visible(i)
        and str(i.get("autocomplete") or "").lower() != "one-time-code"
    ]
    if len(boxes) != 3:
        return f"biểu mẫu «{region}» có {len(boxes)} ô nhập (mong đợi 3)"
    others = [b for b in boxes if b is not pw[0]]
    booking = [b for b in others if _BOOKING_RX.search(_name(b))]
    if len(booking) != 1:
        return f"không xác định duy nhất ô phiếu hẹn ({len(booking)} ứng viên)"
    member = [b for b in others if b is not booking[0]]
    if len(member) != 1 or not _name(member[0]):
        return "không xác định duy nhất ô mã thành viên"
    buttons = [
        i for i in items
        if i.get("role") == "button" and i.get("region") == region and _visible(i) and not _CLOSE_RX.search(_name(i))
    ]
    if len(buttons) != 1:
        return f"biểu mẫu «{region}» có {len(buttons)} nút gửi (mong đợi 1)"
    return member[0], pw[0], booking[0], buttons[0]


def _run_semantic(page: Any, credentials: Mapping[str, Any]) -> dict[str, Any]:
    if not _open_kiosk(page):
        return _result(False, "NOT_FOUND", "Không mở được trạm kiểm thẻ duy nhất -> chuyển sang Agent.")
    plan = _plan_semantic(_items(page, "sp1"))
    if isinstance(plan, str):
        return _result(False, "NOT_FOUND", f"Dò ngữ nghĩa không chắc chắn: {plan} -> chuyển sang Agent.")
    member, pw, booking, submit = plan
    values = (
        (member, str(credentials["member_id"])),
        (pw, str(credentials["password"])),
        (booking, str(credentials["booking_code"])),
    )
    for item, value in values:
        h = ref_handle(page, item["ref"])
        if h is None:
            return _result(False, "STALE_REF", "Ô nhập biến mất giữa chừng -> chuyển sang Agent.")
        h.fill(value, timeout=2000)
    h = ref_handle(page, submit["ref"])
    if h is None:
        return _result(False, "STALE_REF", "Nút gửi biến mất giữa chừng -> chuyển sang Agent.")
    h.click(timeout=2000)
    return _result(
        True, "OK",
        f"Dò ngữ nghĩa: điền 3 ô theo <label> trong «{pw.get('region')}» và bấm «{_name(submit)}» ($0).",
    )


def run_script_pipeline(page: Any, credentials: Mapping[str, Any]) -> dict[str, Any]:
    """Thử chạy kịch bản Playwright cố định ($0, < 1s) ở Tiền Sảnh; nhường cho Agent khi cấu trúc DOM biến đổi.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Pipeline   # $0, không gọi LLM

    Hành vi:
      - Mở trạm kiểm thẻ (nút duy nhất, hiển thị) nếu biểu mẫu chưa hiện.
      - UI tĩnh có đủ 4 selector duy nhất & hiển thị -> điền + gửi (`ok=True`).
      - Ngược lại, nếu bật `SEMANTIC_LOGIN_ENABLED`: dò theo nhãn/role/type=password trong cùng vùng biểu mẫu;
        chỉ gửi khi mọi ô và nút xác định duy nhất.
      - Mọi trường hợp mơ hồ hoặc lỗi -> không crash, trả `fallback_to_agent=True` (Agent dùng `{{VAULT_PASSWORD}}`).
      - Luôn trả `fallback_to_agent=True`: nếu cửa chưa mở sau khi gửi, runner chuyển mượt sang vòng lặp Agent.
    """
    try:
        kiosk_btn = page.get_by_role("button", name="Trạm kiểm thẻ thành viên", exact=True)
        if kiosk_btn.count() == 1 and kiosk_btn.is_visible():
            kiosk_btn.click(timeout=2000)
            _settle(page)
        if _hard_selectors_ready(page):
            return _run_hard(page, credentials)
    except Exception as e:  # noqa: BLE001
        return _result(False, "EXEC_ERROR", f"Nhánh selector cứng lỗi ({type(e).__name__}) -> chuyển sang Agent.")

    if not SEMANTIC_LOGIN_ENABLED:
        return _result(False, "NOT_FOUND", f"Selector cứng không khớp ({_HARD_SELECTORS}) -> chuyển sang Agent.")
    try:
        return _run_semantic(page, credentials)
    except Exception as e:  # noqa: BLE001
        return _result(False, "EXEC_ERROR", f"Nhánh dò ngữ nghĩa lỗi ({type(e).__name__}) -> chuyển sang Agent.")
