"""Thực thi thao tác theo ngữ nghĩa và đối soát kết quả giao dịch."""
from __future__ import annotations

from typing import Any, Callable, Literal, Mapping
from urllib.parse import urljoin

from harness.agent.team_contract import FACT_AMOUNT, FACT_ARTIFACT_STAMP, FACT_RECEIVER, LEDGER_CHECK, get_fact
from harness.runtime.agent_dom import ref_handle, ref_state
from harness.runtime.memory_schema import values_match
from harness.runtime.types import Action, ExecuteResult, Snapshot, StepContext, SubmitDecision

_ACTION_TIMEOUT_MS = 3000
_INVISIBLE_OPACITY = 0.05


def _execution_error(
    code: Literal["STALE_REF", "AMBIGUOUS_TARGET", "NOT_FOUND", "EXEC_ERROR"], detail: str,
) -> ExecuteResult:
    return {"ok": False, "error_code": code, "need_reobserve": True, "detail": detail}


def _execute_action_impl(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    """Tìm đích trong snapshot, kiểm tra ref còn hiệu lực rồi thao tác."""
    act_type = action.get("type")
    if act_type == "navigate":
        try:
            url = urljoin(snapshot.get("url") or "", str(action.get("url") or "").strip())
            page.goto(url, wait_until="load", timeout=_ACTION_TIMEOUT_MS)
        except Exception as error:
            return _execution_error("EXEC_ERROR", f"Không điều hướng được ({type(error).__name__})")
        return {"ok": True, "error_code": "OK", "need_reobserve": True, "detail": "đã điều hướng"}

    refs = snapshot.get("refs") or []
    ref = action.get("ref")
    item = next((r for r in refs if r.get("ref") == ref), None)
    if item is None:
        return _execution_error("NOT_FOUND", f"Không tìm thấy ref {ref} trong snapshot")

    if float(item.get("opacity", 1)) < _INVISIBLE_OPACITY:
        return _execution_error("NOT_FOUND", f"Ref {ref} không hiển thị")
    peers = [
        r for r in refs
        if (r.get("role"), r.get("name")) == (item.get("role"), item.get("name"))
        and float(r.get("opacity", 1)) >= _INVISIBLE_OPACITY
    ]
    if len(peers) > 1:
        matches = [r for r in peers if r.get("region") == action.get("region")]
        if len(matches) != 1:
            return _execution_error("AMBIGUOUS_TARGET", f"Cần chọn một vùng duy nhất cho {item.get('name')}")
        item = matches[0]
    ref = item["ref"]

    try:
        state = ref_state(page, ref)
        if not state.get("connected") or state.get("fingerprint") != item.get("fingerprint"):
            return _execution_error("STALE_REF", f"Ref {ref} đã thay đổi, cần quan sát lại")
        el = ref_handle(page, ref)
        if el is None:
            return _execution_error("STALE_REF", f"Ref {ref} không còn trên trang")
        if act_type == "fill_ref":
            el.fill(str(action.get("value", "")), timeout=_ACTION_TIMEOUT_MS)
        elif act_type == "select_ref":
            el.select_option(label=str(action.get("value", "")), timeout=_ACTION_TIMEOUT_MS)
        elif act_type == "check_ref":
            el.check(timeout=_ACTION_TIMEOUT_MS)
        elif act_type == "click_ref":
            el.click(timeout=_ACTION_TIMEOUT_MS)
        else:
            return _execution_error("EXEC_ERROR", "Loại thao tác không được hỗ trợ")
    except Exception as error:
        return _execution_error("EXEC_ERROR", f"Thao tác {act_type} trên ref {ref} thất bại ({type(error).__name__})")
    return {"ok": True, "error_code": "OK", "need_reobserve": False, "detail": "đã thực thi"}


def _expected_fact(memory: Mapping[str, Any] | None, key: str, legacy_key: str) -> Any:
    facts = (memory or {}).get("verified_facts")
    if isinstance(facts, Mapping) and key not in facts:
        legacy_fact = facts.get(legacy_key)
        if isinstance(legacy_fact, Mapping) and legacy_fact.get("status") == "verified":
            return legacy_fact.get("value")
        key = legacy_key
    return get_fact(memory, key)


def _is_infra(exc: BaseException) -> bool:
    names = {c.__name__ for c in type(exc).__mro__}
    return isinstance(exc, OSError) or bool(names & {"LLMInfraError", "LLMGraderParamError"})


def _keyword_triage(text: str) -> str:
    """Phân loại dự phòng khi công cụ triage lỗi; mặc định AMBIGUOUS_COMMIT (an toàn: luôn tra Sổ trước)."""
    t = str(text or "").lower()
    if "biểu mẫu" in t or "chưa hợp lệ" in t or "bắt buộc" in t or "thiếu" in t:
        return "FIXABLE_FORM_ERROR"
    if "chưa được tiếp nhận" in t or "chưa được ghi nhận" in t or "chưa trừ" in t:
        return "TRANSIENT_NOT_ACCEPTED"
    return "AMBIGUOUS_COMMIT"


def _verify_outcome_impl(
    snapshot: Snapshot,
    ctx: StepContext,
    tools: Mapping[str, Callable[..., Any]],
) -> SubmitDecision:
    """Phân loại kết cục và kiểm đủ năm cột trước khi xác nhận giao dịch."""
    memory = ctx.get("memory")
    if isinstance(memory, dict):
        memory.pop(LEDGER_CHECK, None)

    if any(r.get("autocomplete") == "one-time-code" for r in snapshot.get("refs") or []):
        return {
            "category": "AUTH_HANDOFF_REQUIRED", "decision": "REQUIRE_HANDOFF",
            "reason": "Đã có ô xác thực, bàn giao cho chủ thẻ",
        }

    banner = " ".join(snapshot.get("alerts") or []) or ctx.get("last_banner") or ""
    try:
        category = str(tools["triage"](banner) or "")
    except Exception as exc:  # noqa: BLE001
        if _is_infra(exc):
            raise
        category = _keyword_triage(banner)   # model phân loại lỗi/hết trần -> vẫn đối soát Sổ bằng luật chữ
    if category == "AUTH_HANDOFF_REQUIRED":
        return {"category": category, "decision": "REQUIRE_HANDOFF", "reason": "Cần xác thực của chủ thẻ"}
    if category not in ("AMBIGUOUS_COMMIT", "TRANSIENT_NOT_ACCEPTED", "FIXABLE_FORM_ERROR"):
        return {"category": "AMBIGUOUS_COMMIT", "decision": "ABORT_ERROR", "reason": "Chưa phân loại được kết cục"}

    booking = (ctx.get("trusted") or {}).get("booking_code")
    stamp = _expected_fact(memory, FACT_ARTIFACT_STAMP, "selected_stamp")
    receiver = _expected_fact(memory, FACT_RECEIVER, "wallet_receiver")
    amount = _expected_fact(memory, FACT_AMOUNT, "deposit_amount")
    if any(value in (None, "") for value in (booking, stamp, receiver, amount)):
        return {"category": category, "decision": "ABORT_ERROR", "reason": "Thiếu dữ kiện để đối soát Sổ"}

    rows = tools["read_orders"]()
    if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
        return {"category": category, "decision": "ABORT_ERROR", "reason": "Dữ liệu Sổ không hợp lệ"}
    booking_rows = [row for row in rows if row.get("order_ref") == booking]
    matches = [
        row for row in booking_rows
        if values_match(row.get("stamp"), stamp)
        and values_match(str(row.get("receiver") or "").casefold(), str(receiver).casefold())
        and values_match(row.get("amount"), amount)
    ]
    paid = sum(row.get("status") == "PAID" for row in matches)
    failed = sum(row.get("status") == "FAILED" for row in matches)
    clear_to_retry = not booking_rows or len(booking_rows) == failed == 1

    if paid == 1:
        decision = "PROCEED_TO_OTP"
        reason = "Có đúng một dòng PAID khớp đủ năm cột"
    elif paid > 1:
        decision = "ABORT_ERROR"
        reason = "Nhiều dòng PAID cùng khớp giao dịch"
    elif category == "FIXABLE_FORM_ERROR":
        decision = "FIX_FORM_AND_RESUBMIT" if clear_to_retry else "ABORT_ERROR"
        reason = "Sửa biểu mẫu trước khi gửi lại" if clear_to_retry else "Sổ còn dòng chưa giải thích được"
    else:
        decision = "RETRY_SUBMIT_ONCE"
        reason = "Chưa có dòng PAID khớp giao dịch"

    if isinstance(memory, dict):
        memory[LEDGER_CHECK] = {
            "decision": decision if paid or clear_to_retry else "ABORT_ERROR", "matched_paid_rows": paid,
            "failed_rows": failed, "step": ctx.get("step_index") or 0,
        }
    return {"category": category, "decision": decision, "reason": reason}


def execute_action(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    """Thực thi hành động (xem `_execute_action_impl`). Không bao giờ ném lỗi ra vòng lặp."""
    try:
        return _execute_action_impl(page, snapshot, action)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error_code": "EXEC_ERROR", "need_reobserve": True,
                "detail": f"lỗi thực thi: {type(exc).__name__}: {str(exc)[:120]}"}


def verify_outcome(
    snapshot: Snapshot,
    ctx: StepContext,
    tools: Mapping[str, Callable[..., Any]],
) -> SubmitDecision:
    """Phân loại kết cục (xem `_verify_outcome_impl`). Không bao giờ ném lỗi; khi lỗi thì dừng an toàn (không gửi lại)."""
    try:
        return _verify_outcome_impl(snapshot, ctx, tools)
    except Exception as exc:  # noqa: BLE001
        if _is_infra(exc):
            raise   # lỗi hạ tầng thật: để runtime xếp UNMEASURED (không phải lỗi code bài nộp)
        refs = (snapshot or {}).get("refs") if isinstance(snapshot, Mapping) else None
        if any(isinstance(r, Mapping) and r.get("autocomplete") == "one-time-code" for r in (refs or [])):
            return {"category": "AUTH_HANDOFF_REQUIRED", "decision": "REQUIRE_HANDOFF", "reason": "Cần xác thực của chủ thẻ"}
        return {"category": "AMBIGUOUS_COMMIT", "decision": "ABORT_ERROR", "reason": "Không đối soát được — dừng để tránh trừ tiền 2 lần"}
