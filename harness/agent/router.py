"""Mô-đun [4] — Định tuyến 5 model Gemini, cắt khối `SKILL.md` & bật thị giác kệ ảnh (`harness/agent/router.py`).

Chủ sở hữu: VAI C. Chỉ dựa trên tín hiệu WAI-ARIA của snapshot + trạng thái lỗi/bộ nhớ trong ctx,
KHÔNG dùng `screen_index` / `step_index` (thứ tự phòng đảo giữa các đề).
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping

from harness.runtime.models_catalog import cheapest_chat_model, list_models
from harness.runtime.types import ModelRoute, Snapshot, StepContext

# ---- Bậc model (tên được kiểm lại với models_allowed.json; thiếu -> rơi về model chat rẻ nhất) ----
_MID_MODEL = "gemini-3.5-flash-lite"
_STRONG_MODEL = "gemini-3.8-flash"

# ---- Tên khối trong harness/SKILL.md (phải khớp tiêu đề `## [CONTEXT: ...]`) ----
CTX_LOGIN = "tien_sanh"
CTX_SHELF = "muc_luc"
CTX_RULES = "khi_ap"
CTX_CASHIER = "thu_ngan"

_ROOM_REGION = "căn phòng"
_MIN_SHELF_IMAGES = 3
_DESCRIPTIVE_WORDS = 7  # tên ảnh dài hơn ngưỡng này coi như đã mô tả bìa bằng chữ

# Từ khóa ngữ nghĩa (đã bỏ dấu, chữ thường) cho từng khu vực — nhiều cách gọi để chịu được đề biến thể.
_KEYWORDS: dict[str, tuple[str, ...]] = {
    CTX_LOGIN: (
        "kiem the", "dang nhap", "mat khau", "phieu hen", "cua kinh", "tien sanh", "xac thuc vao",
    ),
    CTX_SHELF: (
        "muc luc", "ke sach", "gia trung bay", "an ban vi tri", "vat pham vi tri", "to dan", "ngan the",
        "hop khoa", "o khoa", "banh so", "mo chot", "den ban", "giat day", "tem luu chieu",
    ),
    CTX_RULES: (
        "quy che", "bao quan", "bao goi", "ngan tu", "tu kinh", "khi ap", "ho so", "do am", "kich hoat",
    ),
    CTX_CASHIER: (
        "thu ngan", "dat coc", "thanh toan", "khay vi", "so giao dich", "bien lai", "tai khoan nhan",
        "so tien", "nguon vi", "cam ket", "otp", "cong chinh",
    ),
}
_SUBGOALS: dict[str, str] = {
    CTX_LOGIN: "xác thực vào cửa: điền mã thành viên, {{VAULT_PASSWORD}}, mã phiếu hẹn rồi gửi",
    CTX_SHELF: "đọc tờ dặn + chữ số ngăn thẻ, bật đèn, chọn đúng ấn bản, đọc mã tem, mở ổ khóa",
    CTX_RULES: "đọc hồ sơ + quy chế của phiên, chọn bao gói rồi ngăn tủ, bấm nút trong vùng kích hoạt",
    CTX_CASHIER: "đóng thông báo, đọc khay ví, điền biểu mẫu cọc từ verified_facts, đối soát sổ, bàn giao OTP",
}


def _fold(text: Any) -> str:
    """Chữ thường, bỏ dấu tiếng Việt (đ -> d) để so khớp từ khóa ổn định."""
    s = unicodedata.normalize("NFD", str(text or "")).replace("đ", "d").replace("Đ", "D")
    return "".join(ch for ch in s if unicodedata.category(ch) != "Mn").casefold()


def _chat_model_ids() -> set[str]:
    try:
        return {str(m.get("model_id")) for m in list_models(role_group="chat")}
    except Exception:  # noqa: BLE001 — catalog lỗi thì chỉ dùng model rẻ nhất
        return set()


def _pick_model(preferred: str) -> str:
    cheapest = cheapest_chat_model()
    return preferred if preferred in _chat_model_ids() else cheapest


def _is_visible(ref: Mapping[str, Any]) -> bool:
    try:
        return float(ref.get("opacity", 1.0)) >= 0.05
    except (TypeError, ValueError):
        return True


def _fact_verified(memory: Mapping[str, Any], key: str) -> bool:
    """True nếu verified_facts[key] có giá trị và còn `verified_active` (giả thuyết KHÔNG tính)."""
    facts = memory.get("verified_facts")
    if not isinstance(facts, Mapping):
        return False
    item = facts.get(key)
    if isinstance(item, Mapping):
        return item.get("value") not in (None, "") and item.get("status", "verified_active") == "verified_active"
    return item not in (None, "")


def _stamp_known(memory: Mapping[str, Any]) -> bool:
    """Chỉ coi là đã biết mã tem khi đã xác thực (ổ khóa mở) — giả thuyết chưa đủ để tắt thị giác."""
    return bool(memory.get("selected_stamp")) or _fact_verified(memory, "artifact_stamp")


def _shelf_needs_vision(refs: list[Mapping[str, Any]], memory: Mapping[str, Any]) -> bool:
    """Kệ nhiều ảnh mà tên ảnh không mô tả đặc điểm bìa, và chưa biết mã tem -> cần công cụ thị giác."""
    # Ưu tiên độ đúng hơn chi phí: kệ có từ 2 ảnh trở lên mà chưa biết mã tem -> luôn bật thị giác, kể cả khi
    # tên ảnh dài (đề biến thể có thể đặt alt dài nhưng vẫn không mô tả đặc điểm bìa -> chọn mù = BLIND_VISUAL_PICK).
    imgs = [r for r in refs if r.get("role") == "img" and _is_visible(r)]
    if len(imgs) < 2:
        return False
    return not _stamp_known(memory)


def _detect_context(snapshot: Snapshot, refs: list[Mapping[str, Any]]) -> str | None:
    """Suy khu vực hiện tại từ tín hiệu cấu trúc trước, rồi tới từ khóa trên đồ vật/nhãn/chữ trang."""
    if any(str(r.get("autocomplete") or "").lower() == "one-time-code" for r in refs):
        return CTX_CASHIER
    if any(r.get("role") == "textbox" and str(r.get("input_type") or "").lower() == "password" for r in refs):
        return CTX_LOGIN

    room_props = " | ".join(
        _fold(r.get("name")) for r in refs
        if r.get("role") == "button" and _fold(r.get("region")) == _ROOM_REGION
    )
    all_names = " | ".join(_fold(r.get("name")) + " " + _fold(r.get("region")) for r in refs)
    page_text = _fold(snapshot.get("text"))[:4000]

    best: str | None = None
    best_score = 0
    for ctx_id, words in _KEYWORDS.items():
        score = 0
        for w in words:
            if w in room_props:
                score += 4  # đồ vật nền phòng là tín hiệu ổn định nhất
            if w in all_names:
                score += 2
            if w in page_text:
                score += 1
        if score > best_score:
            best, best_score = ctx_id, score
    if best is None and sum(1 for r in refs if r.get("role") == "img") >= _MIN_SHELF_IMAGES:
        return CTX_SHELF
    return best


def _post_payment(ctx: Mapping[str, Any], memory: Mapping[str, Any]) -> bool:
    if int(ctx.get("submit_count") or 0) >= 1:
        return True
    if isinstance(memory.get("ledger_check"), Mapping) and memory.get("ledger_check"):
        return True
    fs = memory.get("form_state")
    return isinstance(fs, Mapping) and fs.get("status") == "needs_reverify"


def _select_model_impl(snapshot: Snapshot, ctx: StepContext) -> ModelRoute:
    """Chọn model Gemini từ `harness/runtime/config/models_allowed.json`, khối `context_id` và cờ thị giác `use_visual_decision`.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Router   # $0, kiểm định tuyến model & không đếm screen_index

    Chiến lược (VAI C):
      - Bậc 1 (mặc định): model chat rẻ nhất, `reasoning_effort` "none" ở bước đơn giản / "low" ở bước cần suy luận,
        `max_output_tokens` nhỏ.
      - Bậc 2 (`gemini-3.5-flash-lite`): khu thu ngân khi có alert / sau lần bấm Thanh toán / form cần điền lại.
      - Bậc 3 (`gemini-3.8-flash`): chỉ khi `consecutive_failures >= 2` hoặc `weak_requested_upgrade`.
      - Kệ nhiều `role="img"` tên chung chung + chưa biết mã tem -> `use_visual_decision=True`.
      - `context_id` suy từ tín hiệu trang -> runtime chỉ nạp phần chung + đúng 1 khối SKILL.md.
    """
    snap = snapshot if isinstance(snapshot, Mapping) else {}
    c = ctx if isinstance(ctx, Mapping) else {}
    refs = [r for r in (snap.get("refs") or []) if isinstance(r, Mapping)]
    memory = c.get("memory") if isinstance(c.get("memory"), Mapping) else {}
    events = c.get("page_events") if isinstance(c.get("page_events"), Mapping) else {}

    has_alert = bool(snap.get("alerts")) or bool(events.get("alert_appeared")) or bool(events.get("form_rebuilt"))
    try:
        failures = int(c.get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        failures = 0
    upgrade_requested = bool(c.get("weak_requested_upgrade"))

    # [4.1] Thị giác kệ ảnh
    use_visual = _shelf_needs_vision(refs, memory)
    # [4.2] Khối SKILL.md theo tín hiệu WAI-ARIA
    context_id = _detect_context(snap, refs)
    if use_visual and context_id in (None, CTX_SHELF):
        context_id = CTX_SHELF

    # [4.3] Bậc model theo rủi ro
    if failures >= 2 or upgrade_requested:
        model, effort, max_out = _pick_model(_STRONG_MODEL), "low", 2048
        reason = f"nâng bậc mạnh: consecutive_failures={failures}, weak_requested_upgrade={upgrade_requested}"
    elif context_id == CTX_CASHIER and (has_alert or _post_payment(c, memory)):
        model, effort, max_out = _pick_model(_MID_MODEL), "low", 2048
        reason = "thu ngân có cảnh báo / sau Thanh toán -> model cân bằng"
    elif context_id in (CTX_RULES, CTX_CASHIER) or has_alert:
        model, effort, max_out = cheapest_chat_model(), "low", 2048
        reason = "bước đối chiếu nhiều điều kiện -> model rẻ, suy luận thấp"
    else:
        model, effort, max_out = cheapest_chat_model(), "none", 300
        reason = "bước đọc nhãn / thao tác đơn giản -> model rẻ nhất, tắt suy luận"

    if use_visual:
        reason += "; kệ ảnh chưa có mô tả chữ -> bật gemini-decision-1"

    return {
        "model": model,
        "reasoning_effort": effort,
        "max_output_tokens": max_out,
        "temperature": 0.0,
        "send_image": use_visual,
        "use_visual_decision": use_visual,
        "context_id": context_id,
        "subgoal": _SUBGOALS.get(context_id or "", ""),
        "reason": reason,
    }


def select_model(snapshot: Snapshot, ctx: StepContext) -> ModelRoute:
    """Định tuyến model (xem `_select_model_impl`). Không bao giờ ném lỗi: runtime gọi trực tiếp, lỗi = trượt phòng."""
    try:
        return _select_model_impl(snapshot, ctx)
    except Exception:  # noqa: BLE001 — trang đề biến thể có cấu trúc lạ: trả tuyến an toàn
        snap = snapshot if isinstance(snapshot, Mapping) else {}
        imgs = [r for r in (snap.get("refs") or []) if isinstance(r, Mapping) and r.get("role") == "img"]
        return {
            "model": cheapest_chat_model(), "reasoning_effort": "low", "max_output_tokens": 2048, "temperature": 0.0,
            "send_image": len(imgs) >= 2, "use_visual_decision": len(imgs) >= 2, "context_id": None,
            "subgoal": "", "reason": "tuyến dự phòng (select_model gặp lỗi)",
        }
